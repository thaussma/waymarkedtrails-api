# SPDX-License-Identifier: GPL-3.0-or-later
#
# This file is part of the Waymarked Trails Map Project
# Copyright (C) 2025 Sarah Hoffmann
import falcon
import sqlalchemy as sa

from ...common import params
from ...common.json_writer import JsonWriter
from ...common.router import Router, needs_db
from ...output.wikilink import get_wikipedia_link
from ...output.route_item import DetailedRouteItem, RouteItem
from ...output.elevation import SegmentElevation, get_way_elevation_data


def _parse_include(req):
    raw = req.params.get('include')
    if raw is None:
        return set()
    if isinstance(raw, list):
        raw = raw[0]
    return {p.strip() for p in raw.split(',') if p.strip()}


async def _add_hierarchy(writer, conn, oid, locale, routes_table, hierarchy_table):
    h = hierarchy_table
    r = routes_table

    descendants = [row.child for row in await conn.execute(
        sa.select(h.c.child).where(h.c.parent == oid)
    )]
    node_ids = set(descendants)
    node_ids.add(oid)

    rows = await conn.execute(
        sa.select(*RouteItem.make_selectables(r)).where(r.c.id.in_(node_ids))
    )

    edges_rows = await conn.execute(
        sa.select(h.c.parent, h.c.child)
          .where(h.c.depth == 2)
          .where(h.c.parent.in_(node_ids))
          .where(h.c.child.in_(node_ids))
    )

    edges = {}
    for row in edges_rows:
        edges.setdefault(row.parent, []).append(row.child)

    writer.key('hierarchy').start_object()
    writer.keyval('root', oid)

    writer.key('nodes').start_object()
    for row in rows:
        writer.key(str(row.id))
        RouteItem(writer, row, locale).finish()
        writer.next()
    writer.end_object().next()

    writer.key('edges').start_object()
    for parent, children in edges.items():
        writer.key(str(parent)).value(children).next()
    writer.end_object()

    writer.end_object().next()


class APIDetailsRelation(Router):

    def add_routes(self, app, base):
        base += '/{oid:int(min=1)}'
        app.add_route(base, self, suffix='info')
        app.add_route(base + '/wikilink', self, suffix='wikilink')
        app.add_route(base + '/way-elevation', self, suffix='way_elevation')

    @needs_db
    async def on_get_info(self, conn, req, resp, oid):
        locale = params.get_locale(req)
        include = _parse_include(req)

        r = self.context.db.tables.routes.data
        h = self.context.db.tables.hierarchy.data

        fields = DetailedRouteItem.make_selectables(r)
        if 'top' in include and hasattr(r.c, 'top'):
            fields.append(r.c.top)
        if 'rel_members' in include and hasattr(r.c, 'rel_members'):
            fields.append(r.c.rel_members)

        row = (await conn.execute(sa.select(*fields)
                                    .where(r.c.id == oid))).first()

        if row is None:
            raise falcon.HTTPNotFound()

        writer = JsonWriter()
        res = DetailedRouteItem(writer, row, locale, objtype='relation')

        if 'top' in include and 'top' in row._mapping:
            res.out.keyval('top', row.top)
        if 'level' in include and 'level' in row._mapping:
            res.out.keyval('level', row.level)
        if 'rel_members' in include and 'rel_members' in row._mapping:
            res.out.keyval('rel_members', row.rel_members)
        if 'members' in include:
            rel = self.context.db.osmdata.relation.data
            members = await conn.scalar(sa.select(rel.c.members).where(rel.c.id == oid))
            res.out.keyval('members', members)
        if 'hierarchy' in include:
            await _add_hierarchy(res.out, conn, oid, locale, r, h)

        # add subroutes where applicable
        w = sa.select(h.c.child).distinct()\
              .where(h.c.parent == oid)

        sections = await conn.execute(sa.select(*RouteItem.make_selectables(r))
                                        .where(r.c.id != oid).where(r.c.id.in_(w)))

        if sections.rowcount > 0:
            res.add_extra_route_info('subroutes', sections, locale)

        # add superroutes where applicable
        w = sa.select(h.c.parent).distinct()\
              .where(h.c.child == oid).where(h.c.depth == 2)

        sections = await conn.execute(sa.select(*RouteItem.make_selectables(r))
                                        .where(r.c.id != oid).where(r.c.id.in_(w)))

        if sections.rowcount > 0:
            res.add_extra_route_info('superroutes', sections, locale)

        res.finish()
        writer.to_response(resp)

    @needs_db
    async def on_get_wikilink(self, conn, req, resp, oid):
        locale = params.get_locale(req)

        r = self.context.db.osmdata.relation.data

        url = get_wikipedia_link(
                 await conn.scalar(sa.select(r.c.tags).where(r.c.id == oid)),
                 locale)

        if url is None:
            raise falcon.HTTPNotFound()

        raise falcon.HTTPSeeOther(url)

    @needs_db
    async def on_get_way_elevation(self, conn, req, resp, oid):
        max_segment_len = params.as_int(req, 'simplify',  default=0, vmin=2)
        step = max(max_segment_len/10, min(max_segment_len, 50))

        if self.context.dem is None:
            raise falcon.HTTPRouteNotFound()

        h = self.context.db.tables.hierarchy.data
        s = self.context.db.tables.relway.data

        rels = sa.select(h.c.child).where(h.c.parent == oid)\
                 .union(sa.select(oid))\
                 .scalar_subquery()

        ways, bbox = await get_way_elevation_data(conn, s.c.id, s.c.geom,
                                                  s.c.rels.overlap(sa.func.array(rels)),
                                                  step)

        if not ways:
            raise falcon.HTTPNotFound()

        ele = SegmentElevation(self.context.dem, bbox, max_segment_len=max_segment_len)
        for w in ways:
            ele.add_segment(step=step, **w)

        return ele.to_response(resp)
