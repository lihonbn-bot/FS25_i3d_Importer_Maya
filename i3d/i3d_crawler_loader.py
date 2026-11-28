"""
i3d_crawler_loader.py — FS25 crawler tracks (Maya 版)

负责解析履带、对齐放置、以及将平网格变形贴合到履带包络路径上。
"""

import itertools
import math
import re

import maya.api.OpenMaya as om2
import maya.cmds as cmds

from . import (i3d_crawler_path, i3d_reference_loader, i3d_wheel_loader,
               i3d_wheel_resolver)

_CRAWLER_TAG = "_i3d_crawler_import"
_STRIP_MIN_Y = 5.0
_SEGMENT_MIN_COUNT = 8
_FAR_LOD_RE = re.compile(r'[_:]lod([1-9]\d*)$', re.IGNORECASE)

# ============================================================
# 通用工具
# ============================================================

def _descendants(root):
    out = []
    stack = [root]
    while stack:
        node = stack.pop()
        out.append(node)
        children = cmds.listRelatives(node, children=True, type='transform', fullPath=True) or []
        stack.extend(children)
    return out

def _join_path(base, rel):
    return (base + rel) if base.endswith(">") else (base + "|" + rel)

def _hide_subtree(root):
    for o in _descendants(root):
        try:
            cmds.setAttr(f"{o}.visibility", 0)
        except Exception:
            pass
        try:
            if cmds.attributeQuery('_i3d_invisible_in_ge', node=o, exists=True):
                cmds.setAttr(f"{o}._i3d_invisible_in_ge", '1', type='string')
            else:
                cmds.addAttr(o, longName='_i3d_invisible_in_ge', dataType='string')
                cmds.setAttr(f"{o}._i3d_invisible_in_ge", '1', type='string')
        except Exception:
            pass

def _remove_subtree(root):
    try:
        cmds.delete(root)
    except Exception:
        pass

def remove_crawlers(import_id):
    victims = []
    for o in cmds.ls(type='transform', long=True) or []:
        if i3d_wheel_loader._get_str_attr(o, _CRAWLER_TAG) == import_id:
            victims.append(o)
    
    tagged_set = set(victims)
    roots = []
    for o in victims:
        parent = cmds.listRelatives(o, parent=True, fullPath=True)
        if not parent or parent[0] not in tagged_set:
            roots.append(o)
            
    for r in roots:
        _remove_subtree(r)
    return len(roots)

def _hide_root_for_path(roots, node_path):
    if not node_path:
        return None
    for r in roots:
        for o in _descendants(r):
            if i3d_wheel_loader._get_str_attr(o, 'i3d_node_path') == node_path:
                return o
    return None

def _mesh_y_extent(mesh_obj):
    shapes = cmds.listRelatives(mesh_obj, shapes=True, fullPath=True) or []
    if not shapes:
        return 0.0
    bb = cmds.exactWorldBoundingBox(shapes[0])
    return bb[4] - bb[1] # Y max - Y min

def _mesh_z_extent(mesh_obj):
    shapes = cmds.listRelatives(mesh_obj, shapes=True, fullPath=True) or []
    if not shapes:
        return 0.0
    bb = cmds.exactWorldBoundingBox(shapes[0])
    return bb[5] - bb[2] # Z max - Z min

def _bbox_radius(node):
    """节点自身或其子 mesh 的包围盒估算半径（无 tire 时的兜底）。

    返回最大子 mesh 的 max(Y 跨度, Z 跨度) / 2。用于 DT75 / A600 这类
    inline physics 车轮——没有导入 tire 网格时，用负重轮自身几何近似半径。
    """
    best = 0.0
    for o in [node] + _descendants(node):
        shapes = cmds.listRelatives(o, shapes=True, fullPath=True) or []
        if not shapes:
            continue
        bb = cmds.exactWorldBoundingBox(shapes[0])
        dy = bb[4] - bb[1]
        dz = bb[5] - bb[2]
        r = max(dy, dz) / 2.0
        if r > best:
            best = r
    return best

def _tire_ref(link_obj):
    best, best_d = None, 0.0
    for o in _descendants(link_obj):
        shapes = cmds.listRelatives(o, shapes=True)
        if not shapes: continue
        if cmds.getAttr(f"{o}.visibility") == 0: continue
        if i3d_wheel_loader._get_str_attr(o, '_i3d_invisible_in_ge') == '1': continue
        if not i3d_wheel_loader._get_str_attr(o, '_i3d_wheel_import'): continue
        
        bb = cmds.exactWorldBoundingBox(o)
        dy = bb[4] - bb[1]
        dz = bb[5] - bb[2]
        d = max(dy, dz)
        if d > best_d:
            best, best_d = o, d
            
    if best is None:
        return None, 0.0
    pos = cmds.xform(best, q=True, translation=True, worldSpace=True)
    return om2.MVector(pos[0], pos[1], pos[2]), best_d / 2.0

def _owns_variant(strip, stem):
    if not stem:
        return True
    s = stem.lower()
    long_strip = cmds.ls(strip, long=True) or []
    if not long_strip:
        return True
    shapes = cmds.listRelatives(long_strip[0], shapes=True, fullPath=True) or []
    if not shapes:
        return True
    sgs = cmds.listConnections(shapes[0], type='shadingEngine') or []
    for sg in sgs:
        if s in sg.lower():
            return True
    return False

# ============================================================
# 放置逻辑
# ============================================================

def _apply_offset(root, spec):
    off = spec.get("offset")
    if not off or len(off) < 3: return
    ox, oy, oz = off[0], off[1], off[2]
    cmds.xform(root, translation=(ox, oy, oz), relative=True, worldSpace=True)

def _resolve_unique_links(link_wheels, find_fn, n=2):
    """按 link_wheels 顺序解析 Maya 对象并去重，返回最多 n 个不同对象。

    A600 的 <crawler wheelNodes="frontWheelLeft 0>0|0|0|0 ..."> 里，
    短名 frontWheelLeft 与路径 0>0|0|0|0 指向同一个 transform；
    不去重会让 _place_by_wheels 收到两个相同对象，link_d=0，
    从而选错 rotating 轮对。find_fn 是 _place_crawler 里的 _find_obj。
    """
    seen = set()
    out = []
    for key in link_wheels:
        o = find_fn(key)
        if o is None:
            continue
        full = cmds.ls(o, long=True) or [o]
        if full[0] in seen:
            continue
        seen.add(full[0])
        out.append(o)
        if len(out) >= n:
            break
    return out


def _place_by_wheels(root, l_objs, rotating, show, report=None):
    l0 = om2.MVector(cmds.xform(l_objs[0], q=True, translation=True, worldSpace=True))
    l1 = om2.MVector(cmds.xform(l_objs[1], q=True, translation=True, worldSpace=True))
    link_d = (l1 - l0).length()
    if link_d < 1e-6:
        if report:
            report(f"_place_by_wheels: link_d={link_d:.6f} (~0), skip", "WARNING")
        return False

    by_path = {i3d_wheel_loader._get_str_attr(o, 'i3d_node_path'): o for o in _descendants(root)}
    cw = {}
    for node, _r in rotating:
        o = by_path.get(_join_path(show, node))
        if o:
            cw[node] = om2.MVector(cmds.xform(o, q=True, translation=True, worldSpace=True))
    if len(cw) < 2: return False

    best = None
    for a, b in itertools.combinations(cw, 2):
        score = abs((cw[b] - cw[a]).length() - link_d)
        if best is None or score < best[0]:
            best = (score, a, b)
    _, a, b = best

    dl = l1 - l0
    opt = []
    for i, j in ((a, b), (b, a)):
        dc = cw[j] - cw[i]
        ang = math.atan2(dl.z, dl.x) - math.atan2(dc.z, dc.x)
        ang = (ang + math.pi) % (2 * math.pi) - math.pi
        opt.append((abs(ang), i, ang))
    opt.sort()
    _, i, ang = opt[0]

    if report:
        parent = cmds.listRelatives(root, parent=True, fullPath=True)
        report(f"_place_by_wheels: root={root} parent={parent} "
               f"l0=({l0.x:.3f},{l0.y:.3f},{l0.z:.3f}) "
               f"best=({a},{b}) i={i} ang_deg={math.degrees(ang):.3f}",
               "DEBUG")

    # 矩阵法：T_l0 * Ry * T_cw_inv * M
    # 把 world 空间 cw[i] 绕 Y 旋转 ang，再平移到 l0。
    # 一次性写入 matrix，不依赖 relative/worldSpace 的中间状态。
    M = om2.MMatrix(cmds.xform(root, q=True, matrix=True, worldSpace=True))
    p = cw[i]
    c, s = math.cos(ang), math.sin(ang)
    Ry = om2.MMatrix([
        [ c, 0, s, 0],
        [ 0, 1, 0, 0],
        [-s, 0, c, 0],
        [ 0, 0, 0, 1],
    ])
    T_inv = om2.MMatrix([
        [1, 0, 0, -p.x],
        [0, 1, 0, -p.y],
        [0, 0, 1, -p.z],
        [0, 0, 0, 1],
    ])
    T_l0 = om2.MMatrix([
        [1, 0, 0, l0.x],
        [0, 1, 0, l0.y],
        [0, 0, 1, l0.z],
        [0, 0, 0, 1],
    ])

    N = T_l0 * Ry * T_inv * M
    tx, ty, tz = N[3], N[7], N[11]
    ry_rad = math.atan2(N[2], N[0])
    cmds.xform(root, translation=(tx, ty, tz), worldSpace=True)
    cmds.xform(root, rotation=(0.0, math.degrees(ry_rad), 0.0), worldSpace=True)

    if report:
        actual = om2.MVector(cmds.xform(root, q=True, translation=True,
                                        worldSpace=True))
        diff = (actual - l0).length()
        report(f"_place_by_wheels: T_after=({actual.x:.3f},{actual.y:.3f},"
               f"{actual.z:.3f}) T_target=({l0.x:.3f},{l0.y:.3f},{l0.z:.3f}) "
               f"diff={diff:.4f}", "DEBUG")
    return True

def _place_at_link_wheels(root, l_objs, spec):
    back_c = _tire_ref(l_objs[0])[0] or om2.MVector(cmds.xform(l_objs[0], q=True, translation=True, worldSpace=True))
    front_c = _tire_ref(l_objs[1])[0] or om2.MVector(cmds.xform(l_objs[1], q=True, translation=True, worldSpace=True))
    d = front_c - back_c
    fwd = d.normal() if d.length() > 1e-9 else om2.MVector(0, -1, 0)
    origin = back_c.copy()
    
    off = spec.get("offset")
    if off and len(off) >= 3:
        up = om2.MVector(0, 0, 1)
        origin += up ^ fwd * off[0] + up * off[1] + fwd * off[2]
        
    cur_pos = om2.MVector(cmds.xform(root, q=True, translation=True, worldSpace=True))
    cmds.xform(root, translation=(origin - cur_pos), relative=True, worldSpace=True)

def _place_crawler(root, spec, links, report=None):
    show = spec.get("show_path")
    link_wheels = spec.get("link_wheels") or []
    rotating = spec.get("rotating") or []

    def _find_obj(key):
        if not key: return None
        if "|" in key or ">" in key:
            for o in cmds.ls(type='transform', long=True) or []:
                if i3d_wheel_loader._get_str_attr(o, 'i3d_node_path') == key:
                    return o
            return None
        return links.get(key)

    if len(link_wheels) >= 2 and rotating and show:
        l_objs = _resolve_unique_links(link_wheels, _find_obj, 2)
        if report:
            report(f"_place_crawler: branch1 link_wheels={link_wheels[:4]} "
                   f"unique={[cmds.ls(o, long=True)[0] if cmds.ls(o, long=True) else o for o in l_objs]}",
                   "DEBUG")
        if len(l_objs) >= 2 and _place_by_wheels(root, l_objs, rotating, show, report=report):
            _apply_offset(root, spec)
            return cmds.ls(root, long=True)[0] if cmds.objExists(root) else None

    if len(link_wheels) >= 2 and not rotating:
        l_objs = [_find_obj(x) for x in link_wheels[:2]]
        if all(l_objs):
            _place_at_link_wheels(root, l_objs, spec)
            return cmds.ls(root, long=True)[0] if cmds.objExists(root) else None
        if report: report(f"Crawler link wheels {link_wheels[:2]} not found", "WARNING")
        return None

    link_node = spec.get("link_node")
    if link_node:
        mount = _find_obj(link_node)
        if mount is None:
            if report: report(f"Crawler link node {link_node} not found", "WARNING")
            return None
            
        # 关键修改：接收 _apply_placement 返回的新路径
        new_root = i3d_wheel_loader._apply_placement(root, {"drive": mount, "locx": 0, "rotz": 0})
        _apply_offset(new_root, spec)
        return new_root

    if link_wheels and rotating and show:
        link_obj = _find_obj(link_wheels[0])
        if report:
            report(f"_place_crawler: branch4 fallback link={link_wheels[0]} "
                   f"resolved={bool(link_obj)}", "DEBUG")
        if link_obj is None: return None
        r_max = max(r for _, r in rotating)
        big = [n for n, r in rotating if abs(r - r_max) < 1e-6]
        by_path = {i3d_wheel_loader._get_str_attr(o, 'i3d_node_path'): o for o in _descendants(root)}
        craw = by_path.get(_join_path(show, big[0])) if big else None
        if craw is None: return None
        
        l_pos = cmds.xform(link_obj, q=True, translation=True, worldSpace=True)
        c_pos = cmds.xform(craw, q=True, translation=True, worldSpace=True)
        t = (om2.MVector(l_pos[0], l_pos[1], l_pos[2]) - om2.MVector(c_pos[0], c_pos[1], c_pos[2]))
        cmds.xform(root, translation=(t.x, t.y, t.z), relative=True, worldSpace=True)
        _apply_offset(root, spec)
        return cmds.ls(root, long=True)[0] if cmds.objExists(root) else None
    return None

# ============================================================
# 网格变形 (Wrap)
# ============================================================

def _deform_strip(strip, root, pts, cum, length, track_width=1.0, true_z_range=None):
    long_strip = cmds.ls(strip, long=True) or []
    if not long_strip:
        return
    strip = long_strip[0]

    try:
        cmds.setAttr(f"{strip}.visibility", 1)
    except Exception:
        pass
    try:
        if cmds.attributeQuery('_i3d_invisible_in_ge', node=strip, exists=True):
            cmds.setAttr(f"{strip}._i3d_invisible_in_ge", '0', type='string')
    except Exception:
        pass

    sel = om2.MSelectionList()
    sel.add(strip)
    dag = sel.getDagPath(0)
    fn_dag = om2.MFnDagNode(dag)
    if fn_dag.childCount() == 0:
        return
    shape_dag = om2.MDagPath()
    fn_dag.getPath(shape_dag, 0)
    mesh_path = shape_dag.fullPathName()

    sel_mesh = om2.MSelectionList()
    sel_mesh.add(mesh_path)
    fn_mesh = om2.MFnMesh(sel_mesh.getDependNode(0))
    
    root_matrix = om2.MMatrix(cmds.xform(root, q=True, matrix=True, worldSpace=True))
    strip_matrix = om2.MMatrix(cmds.xform(strip, q=True, matrix=True, worldSpace=True))
    to_root = strip_matrix * root_matrix.inverse()
    from_root = to_root.inverse()
    
    points = fn_mesh.getPoints()
    rlp = [om2.MPoint(p) * to_root for p in points]
    
    xs = [p.x for p in rlp]
    x_min, x_max = (min(xs), max(xs)) if xs else (0,0)
    width = x_max - x_min
    x_c = (x_min + x_max) / 2.0
    ys = [p.y for p in rlp]
    y_ref = (min(ys) + max(ys)) / 2.0 if ys else 0.0
    
    zs = [p.z for p in rlp]
    z_min = min(zs) if zs else 0.0
    z_range = (max(zs) - z_min) if zs else 1.0
    if z_range < 1e-6:
        return
        
    effective_z_range = true_z_range if (true_z_range and true_z_range > 0) else z_range

    for i, p in enumerate(rlp):
        s = (p.z - z_min) / effective_z_range
        
        # === 核心修复：环形回绕 ===
        # 超出 1.0 的部分，让它绕回 0.0 附近；小于 0.0 的部分，让它绕到 1.0 附近。
        # 因为原模型首尾是咬合的，绕回去后刚好能在空间中完美重叠咬合，绝不拉丝。
        if s > 1.0:
            s = s - 1.0
        elif s < 0.0:
            s = s + 1.0
            
        (a, b), (ta, tb) = i3d_crawler_path.sample(pts, cum, length, s * length)

        # 修正法线方向，确保厚度向外        
        na, nb = -tb, ta
        off = p.y - y_ref
        px = x_c + (p.x - x_c) * track_width

        new_p = om2.MPoint(px, a + na * off, b + nb * off) * from_root
        points[i] = new_p
        
    fn_mesh.setPoints(points)


def _deform_strip_z(strip, root, pts, cum, length, track_width=1.0, true_z_range=None):
    long_strip = cmds.ls(strip, long=True) or []
    if not long_strip:
        return
    strip = long_strip[0]

    try:
        cmds.setAttr(f"{strip}.visibility", 1)
    except Exception:
        pass
    try:
        if cmds.attributeQuery('_i3d_invisible_in_ge', node=strip, exists=True):
            cmds.setAttr(f"{strip}._i3d_invisible_in_ge", '0', type='string')
    except Exception:
        pass

    shapes = cmds.listRelatives(strip, shapes=True, fullPath=True) or []
    if not shapes:
        return
    mesh_path = shapes[0]

    sel_mesh = om2.MSelectionList()
    sel_mesh.add(mesh_path)
    fn_mesh = om2.MFnMesh(sel_mesh.getDependNode(0))

    root_matrix = om2.MMatrix(cmds.xform(root, q=True, matrix=True, worldSpace=True))
    strip_matrix = om2.MMatrix(cmds.xform(strip, q=True, matrix=True, worldSpace=True))
    to_root = strip_matrix * root_matrix.inverse()
    from_root = to_root.inverse()

    points = fn_mesh.getPoints()
    rlp = [om2.MPoint(p) * to_root for p in points]

    xs = [p.x for p in rlp]
    x_min, x_max = (min(xs), max(xs)) if xs else (0, 0)
    width = x_max - x_min
    x_c = (x_min + x_max) / 2.0
    ys = [p.y for p in rlp]
    y_ref = (min(ys) + max(ys)) / 2.0 if ys else 0.0
    
    zs = [p.z for p in rlp]
    z_min = min(zs) if zs else 0.0
    z_range = (max(zs) - z_min) if zs else 1.0
    if z_range < 1e-6:
        return
        
    effective_z_range = true_z_range if (true_z_range and true_z_range > 0) else z_range

    for i, p in enumerate(rlp):
        s = (p.z - z_min) / effective_z_range
        
        # === 核心修复：环形回绕 ===
        if s > 1.0:
            s = s - 1.0
        elif s < 0.0:
            s = s + 1.0
            
        (a, b), (ta, tb) = i3d_crawler_path.sample(pts, cum, length, s * length)

        na, nb = -tb, ta
        off = p.y - y_ref
        px = x_c + (p.x - x_c) * track_width

        new_p = om2.MPoint(px, a + na * off, b + nb * off) * from_root
        points[i] = new_p

    fn_mesh.setPoints(points)


def _distribute_segments(parts, root, pts, cum, length, track_width=1.0):
    parts = sorted(parts)
    valid_parts = [o for o in parts if cmds.objExists(o) and cmds.nodeType(o) == 'transform']
    n = len(valid_parts)
    if n == 0 or not pts:
        return

    for i, part in enumerate(valid_parts):
        # 1. 旋转前先量厚度（模型局部 Y 半厚度）
        bb0 = cmds.exactWorldBoundingBox(part)
        thickness = (bb0[4] - bb0[1]) / 2.0

        # 2. 采样包络线
        s = i / float(n)
        (a, b), (ta, tb) = i3d_crawler_path.sample(pts, cum, length, s * length)

        tl = math.hypot(ta, tb) or 1.0
        ta_n, tb_n = ta / tl, tb / tl
        angle = math.degrees(math.atan2(-ta_n, tb_n)) + 180
        na, nb = -tb_n, ta_n   # 法线；若翻面改成 tb_n, -ta_n

        # 3. 先只旋转（绕世界 X 轴）
        cmds.xform(part, rotation=(angle, 0, 0), ws=True)

        # 4. 旋转后重新算包围盒中心（旋转会让中心移动）
        bb = cmds.exactWorldBoundingBox(part)
        cx = (bb[0] + bb[3]) / 2.0
        cy = (bb[1] + bb[4]) / 2.0
        cz = (bb[2] + bb[5]) / 2.0

        # 5. 目标点（含法线方向厚度补偿）
        target_y = a + na * thickness
        target_z = b + nb * thickness

        # 6. 相对平移，把包围盒中心推到目标点
        root_x = cmds.xform(root, q=True, translation=True, ws=True)[0]
        dx = root_x - cx
        dy = target_y - cy
        dz = target_z - cz
        cmds.xform(part, translation=(dx, dy, dz), relative=True, ws=True)

        if i < 2 or i >= n - 2:
            print(f"[Check] 零件 {i}: 角度={angle:.1f}°, 目标Y/Z=({target_y:.2f}, {target_z:.2f})")

def _resolve_link_obj(key, links):
    """按 i3dMapping id 或 i3d_node_path 查找 Maya 对象。"""
    if not key:
        return None
    if "|" in key or ">" in key:
        for o in cmds.ls(type='transform', long=True) or []:
            if i3d_wheel_loader._get_str_attr(o, 'i3d_node_path') == key:
                return o
        return None
    return links.get(key)

def _wrap_from_link_wheels(root, spec, links, report=None):
    show = spec.get("show_path")
    link_wheels = spec.get("link_wheels") or []
    if not show or len(link_wheels) < 2:
        if report:
            report(f"Crawler wrap skipped: show={show!r} link_wheels={link_wheels}", "DEBUG")
        return

    l_objs = [_resolve_link_obj(x, links) for x in link_wheels[:2]]
    if not all(l_objs):
        if report:
            report(f"Crawler wrap skipped: link wheels {link_wheels[:2]} not resolved",
                   "WARNING")
        return

    refs = [_tire_ref(o) for o in l_objs]
    radius = max((r for _c, r in refs), default=0.0)

    # 兜底：DT75/A600 这类 inline physics 车轮没有导入 tire 网格，
    # 用节点自身（或其子 mesh）的包围盒估算半径。
    if radius <= 0.0:
        for o in l_objs:
            est = _bbox_radius(o)
            if est > radius:
                radius = est
    if radius <= 0.0:
        if report:
            report(f"Crawler wrap skipped: no radius for {show}", "WARNING")
        return

    root_inv = om2.MMatrix(cmds.xform(root, q=True, matrix=True,
                                       worldSpace=True)).inverse()
    centres = [c if c is not None
               else om2.MVector(cmds.xform(o, q=True, translation=True,
                                            worldSpace=True))
               for (c, _r), o in zip(refs, l_objs)]

    wheels = []
    for c in centres:
        local_c = om2.MPoint(c) * root_inv
        wheels.append((local_c.y, local_c.z, radius))
    pts, cum, length = i3d_crawler_path.build_belt_path(wheels)
    if report:
        report(f"_wrap_crawler: belt inputs (local y,z,r)={wheels}, "
               f"length={length:.3f}", "DEBUG")
        report(f"_wrap_crawler: belt pts count={len(pts)}, "
               f"first={pts[0] if pts else None}, last={pts[-1] if pts else None}",
               "DEBUG")
    if length <= 0.0:
        return
    
    # ... 后面找 strip 和 _deform_strip 代码保持不变 ...
    
    prefix = show if show.endswith(">") else show + "|"
    def _in_show(o):
        while o:
            p = i3d_wheel_loader._get_str_attr(o, 'i3d_node_path')
            if p is not None:
                return p == show or p.startswith(prefix)
            o = cmds.listRelatives(o, parent=True)[0] if cmds.listRelatives(o, parent=True) else None
        return False

    groups = {}
    for o in _descendants(root):
        shapes = cmds.listRelatives(o, shapes=True)
        if not shapes: continue
        if cmds.getAttr(f"{o}.visibility") == 0: continue
        if i3d_wheel_loader._get_str_attr(o, '_i3d_invisible_in_ge') == '1': continue
        if not _in_show(o): continue
        if _mesh_y_extent(o) >= _STRIP_MIN_Y: continue
        
        parent = cmds.listRelatives(o, parent=True, fullPath=True)
        if parent:
            groups.setdefault(parent[0], []).append(o)
            
    print(f"\n[Check] === _wrap_segments_under_show ===")
    print(f"[Check] 找到的父节点分组数量: {len(groups)}")
    for parent, objs in groups.items():
        print(f"  - 父节点: {parent.split('|')[-1]} | 子零件数量: {len(objs)}")

    seg_sets = [v for v in groups.values() if len(v) >= _SEGMENT_MIN_COUNT]
    if not seg_sets: return
    track_width = spec.get("track_width") or 1.0
    for parts in seg_sets:
        _distribute_segments(parts, root, pts, cum, length, track_width)

def _wrap_segments_under_show(root, spec, pts, cum, length, desc,
                               show, prefix, report=None):
    """在 show 子树下找同 parent 的分段 mesh 组，沿 belt path 分布。

    用于 DT75 这类"有 rotatingParts、但没有整条 strip、只有许多小段"的履带。
    """
    def _in_show(o):
        cur = o
        while cur:
            p = i3d_wheel_loader._get_str_attr(cur, 'i3d_node_path')
            if p is not None:
                return p == show or p.startswith(prefix)
            parent = cmds.listRelatives(cur, parent=True, fullPath=True)
            cur = parent[0] if parent else None
        return False

    rotating_paths = set()
    for node, _r in (spec.get("rotating") or []):
        rotating_paths.add(_join_path(show, node))

    groups = {}
    for o in desc:
        if not _in_show(o):
            continue
        p = i3d_wheel_loader._get_str_attr(o, 'i3d_node_path') or ""
        if p in rotating_paths:
            continue
        shapes = cmds.listRelatives(o, shapes=True, fullPath=True) or []
        if not shapes:
            continue
            
        # 严格剔除 LOD1 及以上，保留 LOD0
        long_name = cmds.ls(o, long=True)[0].lower()
        if 'lod1' in long_name or 'lod2' in long_name or 'lod3' in long_name:
            continue
        short = o.rsplit('|', 1)[-1].lower()
        if 'mudmesh' in short:
            continue

        parent = cmds.listRelatives(o, parent=True, fullPath=True)
        if parent:
            groups.setdefault(parent[0], []).append(o)

    track_width = spec.get("track_width") or 1.0
    for parent, parts in groups.items():
        if len(parts) >= 10:
            print(f"\n[Check] 开始排布零件组: {parent.split('|')[-1]}, 数量: {len(parts)}")
            _distribute_segments(parts, root, pts, cum, length, track_width)


def _wrap_crawler(root, spec, links=None, report=None):
    show = spec.get("show_path")
    rotating = spec.get("rotating") or []
    if not show: return
    if not rotating:
        # 尝试链段式包绕
        _wrap_from_link_wheels(root, spec, links or {}, report=report)
        
        # 新增：如果是单带式（没有链段），尝试找到大平面进行包绕
        desc = _descendants(root)
        strips = [o for o in desc if (i3d_wheel_loader._get_str_attr(o, 'i3d_node_path') or "").startswith(show) and _mesh_y_extent(o) >= _STRIP_MIN_Y]
        if strips and len((spec.get("link_wheels") or [])) >= 2:
            l_objs = [links.get(x) for x in spec.get("link_wheels")[:2]]
            if all(l_objs):
                refs = [_tire_ref(o) for o in l_objs]
                radius = max((r for _c, r in refs), default=0.0)
                if radius > 0.0:
                    root_inv = om2.MMatrix(cmds.xform(root, q=True, matrix=True, worldSpace=True)).inverse()
                    centres = [c if c is not None else om2.MVector(cmds.xform(o, q=True, translation=True, worldSpace=True)) for (c, _r), o in zip(refs, l_objs)]
                    wheels = []
                    for c in centres:
                        local_c = om2.MPoint(c) * root_inv
                        wheels.append((local_c.y, local_c.z, radius))
                    pts, cum, length = i3d_crawler_path.build_belt_path(wheels)
                    if length > 0.0:
                        track_width = spec.get("track_width") or 1.0
                        for o in strips:
                            _deform_strip(o, root, pts, cum, length, track_width)
        return

    # rotating 分支
    desc = _descendants(root)
    by_path = {i3d_wheel_loader._get_str_attr(o, 'i3d_node_path'): o for o in desc}
    stem = spec.get("stem") or ""

    print(f"\n[Check] === _wrap_crawler 开始 ===")
    print(f"[Check] rotating 数量: {len(rotating)}")
    print(f"[Check] show_path: {show}")
    
    #if report:
    #    report(f"_wrap_crawler: show={show!r} rotating={len(rotating)}", "DEBUG")

    root_inv = om2.MMatrix(cmds.xform(root, q=True, matrix=True, worldSpace=True)).inverse()
    wheels = []
    for node, xml_radius in rotating:
        key = _join_path(show, node)
        o = by_path.get(key)
        if o is None:
            continue
        # ...
        p = om2.MPoint(cmds.xform(o, q=True, translation=True, worldSpace=True)) * root_inv
        
        # === 新增：使用实际网格的包围盒半径 ===
        actual_r = 0.0
        shapes = cmds.listRelatives(o, shapes=True, fullPath=True) or []
        if shapes:
            bb = cmds.exactWorldBoundingBox(shapes[0])
            # 取 Y 和 Z 跨度的一半作为实际半径
            dy = (bb[4] - bb[1]) / 2.0
            dz = (bb[5] - bb[2]) / 2.0
            actual_r = max(dy, dz)
            
        # 如果实际模型确实存在，并且大于 XML 的半径，就用实际半径
        # 否则回退到 XML 的半径
        final_radius = actual_r if actual_r > 0.01 else xml_radius
        
        wheels.append((p.y, p.z, final_radius))

    #if report:
    #    report(f"_wrap_crawler: wheels resolved={len(wheels)} / {len(rotating)}", "DEBUG")

    if len(wheels) < 2:
        if report:
            report(f"Crawler {show}: only {len(wheels)} rotating wheel(s) resolved", "WARNING")
        return
    pts, cum, length = i3d_crawler_path.build_belt_path(wheels)
    if length <= 0.0:
        return

    prefix = show if show.endswith(">") else show + "|"

    def _is_strip(o):
        y = _mesh_y_extent(o)
        z = _mesh_z_extent(o)
        if y >= _STRIP_MIN_Y:
            return True
        if z >= _STRIP_MIN_Y and y < 1.0:
            return True
        return False

    def _is_under(o, ancestor):
        cur = o
        while cur:
            if cur == ancestor:
                return True
            parent = cmds.listRelatives(cur, parent=True, fullPath=True)
            cur = parent[0] if parent else None
        return False

    show_node = None
    for o in desc:
        if i3d_wheel_loader._get_str_attr(o, 'i3d_node_path') == show:
            show_node = o
            break

    strips = []
    if show_node is not None:
        for o in desc:
            if not _is_under(o, show_node):
                continue
            if not _is_strip(o):
                continue
            p = i3d_wheel_loader._get_str_attr(o, 'i3d_node_path') or ""
            if not p.startswith(show):
                continue
            strips.append(o)

    print(f"[Check] 找到被判定为连续大网格 (strips) 的数量: {len(strips)}")
    if len(strips) > 0:
        for o in strips[:5]:
            print(f"  - strip: {o.split('|')[-1]} | Y跨度: {_mesh_y_extent(o):.2f} | Z跨度: {_mesh_z_extent(o):.2f}")

    #if report:
    #    report(f"_wrap_crawler: show_node={show_node} strips={len(strips)}",
    #           "DEBUG")
    #    for o in strips:
    #        p = i3d_wheel_loader._get_str_attr(o, 'i3d_node_path') or ""
    #        report(f"  strip full={o} path={p} "
    #               f"Yext={_mesh_y_extent(o):.4f} Zext={_mesh_z_extent(o):.4f}",
    #               "DEBUG")

    # 用同样的 belt path 按段分布。
    if not strips:
        if report:
            report(f"Crawler {show}: rotating={len(rotating)} "
                   f"link_wheels={spec.get('link_wheels')}", "DEBUG")
        _wrap_segments_under_show(root, spec, pts, cum, length, desc,
                                  show, prefix, report)
        return

    own = [o for o in strips if _owns_variant(o, stem)]
    if len(strips) == 1 or not own:
        own = strips

    track_width = spec.get("track_width") or 1.0

    # ===== 临时检测代码开始 =====
    print(f"\n[Check] 开始检测: {show}")
    print(f"[Check] root 世界缩放: {cmds.xform(root, q=True, scale=True)}")
    
    # 看看是否找到了 mudMesh，它的世界长度是多少
    for o in own:
        parent = cmds.listRelatives(o, parent=True, fullPath=True)
        print(f"[Check] 履带节点: {o}")
        if parent:
            children = cmds.listRelatives(parent[0], children=True, type='transform', fullPath=True) or []
            for child in children:
                if 'mudmesh' in child.lower():
                    z_ext = _mesh_z_extent(child)
                    print(f"  -> 找到同级 mudMesh: {child}, 世界长度: {z_ext:.4f}")
    # ===== 临时检测代码结束 =====

    # === 终极修复：全树搜索 + 局部空间防缩放长度计算 ===
    mud_z_length = None
    root_inv_mat = om2.MMatrix(cmds.xform(root, q=True, matrix=True, worldSpace=True)).inverse()
    
    for o in own:
        # 1. 既找自身/子节点，也找兄弟节点
        possible_mud = [o] + _descendants(o)
        parent = cmds.listRelatives(o, parent=True, fullPath=True)
        if parent:
            possible_mud.extend(cmds.listRelatives(parent[0], children=True, fullPath=True) or [])
            
        for child in possible_mud:
            short_name = child.split('|')[-1].lower()
            if 'mudmesh' in short_name:
                shapes = cmds.listRelatives(child, shapes=True, fullPath=True) or []
                if shapes:
                    bb = cmds.exactWorldBoundingBox(shapes[0])
                    # 转换到 root 局部空间，彻底消除车辆缩放影响
                    corners = [
                        om2.MPoint(bb[0], bb[1], bb[2]) * root_inv_mat,
                        om2.MPoint(bb[3], bb[4], bb[5]) * root_inv_mat
                    ]
                    z_ext = abs(corners[1].z - corners[0].z)
                    if z_ext > 1.0:  # 避免找到碎片
                        mud_z_length = z_ext
                        if report:
                            report(f"找到 mudMesh 作为真实长度基准 (局部空间): {mud_z_length:.3f}", "DEBUG")
                        break
        if mud_z_length:
            break
    # =========================================================

    for o in strips:
        if o not in own:
            _hide_subtree(o)
            continue
        y = _mesh_y_extent(o)
        z = _mesh_z_extent(o)
        
        # 如果是零件网格（y z 都不够大），这里将会被跳过，进入后面的 _wrap_segments_under_show
        if y >= _STRIP_MIN_Y:
            _deform_strip(o, root, pts, cum, length, track_width, true_z_range=mud_z_length)
        elif z >= _STRIP_MIN_Y and y < 1.0:
            _deform_strip_z(o, root, pts, cum, length, track_width, true_z_range=mud_z_length)

# ============================================================
# 主入口
# ============================================================

def _spec_sig(specs):
    return repr([(sp.get("i3d"), sp.get("link_node"), tuple(sp.get("link_wheels") or []), sp.get("show_path"), sp.get("offset"), sp.get("track_width"), sp.get("stem")) for sp in specs])

def load_crawlers(vehicle_xml_path, data_dir, import_id, config_index=0, report=None, wrap=True, importer_func=None):
    specs = i3d_wheel_resolver.parse_crawlers(vehicle_xml_path, data_dir, config_index)
    if report:
        report(f"Crawler specs resolved: {len(specs)}", "INFO") # 新增这行
    if not specs:
        remove_crawlers(import_id)
        return 0

    sig = _spec_sig(specs)
    existing = [o for o in cmds.ls(type='transform', long=True) or [] if i3d_wheel_loader._get_str_attr(o, _CRAWLER_TAG) == import_id]
    
    if existing and all(i3d_wheel_loader._get_str_attr(o, "_i3d_crawler_sig") == sig for o in existing):
        return sum(1 for o in existing if (i3d_wheel_loader._get_str_attr(o, 'i3d_node_path') or "").endswith(">"))

    remove_crawlers(import_id)
    links = i3d_wheel_loader._drive_object_map(vehicle_xml_path, import_id)

    templates = {}
    for spec in specs:
        i3d = spec["i3d"]
        if i3d not in templates:
            roots = i3d_reference_loader.import_referenced_i3d(
                i3d, parent=None,
                tags={_CRAWLER_TAG: import_id, "_i3d_crawler_sig": sig},
                report=report, importer_func=importer_func
            )
            templates[i3d] = {i3d_wheel_loader._get_str_attr(r, 'i3d_node_path'): r for r in roots}

    placed = 0
    to_wrap = []
    for spec in specs:
        roots_by_path = templates.get(spec["i3d"]) or {}
        show = spec.get("show_path") or ""
        root_key = show[:show.index(">") + 1] if ">" in show else None
        tmpl = roots_by_path.get(root_key)
        if tmpl is None: continue
        
        # 履带变形必须用普通 duplicate（带独立 mesh），不能用 instanceLeaf
        result = cmds.duplicate(tmpl, name=tmpl.split('|')[-1] + "_inst")[0]
        root = cmds.ls(result, long=True)[0]
        
        for o in _descendants(root):
            i3d_wheel_loader._set_str_attr(o, _CRAWLER_TAG, import_id)
            i3d_wheel_loader._set_str_attr(o, "_i3d_crawler_sig", sig)

        placed_root = _place_crawler(root, spec, links, report=report)
        if not placed_root:
            _remove_subtree(root)
            continue
        root = placed_root
            
        i3d_wheel_loader._hide_lod_and_mud(root)

        hp = spec.get("hide_path")
        hide_key = hp[:hp.index(">") + 1] if hp and ">" in hp else None

        if hp and hp != show and hide_key == root_key:
            hide_root = _hide_root_for_path([root], hp)
            if report:
                report(f"_hide_subtree: show={show!r} hp={hp!r} "
                       f"hide_root={hide_root}", "DEBUG")
            if hide_root is not None:
                _hide_subtree(hide_root)

        to_wrap.append((root, spec))
        placed += 1

    for roots_by_path in templates.values():
        for tmpl in roots_by_path.values():
            if tmpl is not None:
                _remove_subtree(tmpl)
                if cmds.objExists(tmpl):
                    if report:
                        report(f"Crawler template still exists after delete: {tmpl}",
                               "WARNING")

    if wrap and to_wrap:
        for root, spec in to_wrap:
            try:
                _wrap_crawler(root, spec, links=links, report=report)
            except Exception as exc:
                if report: report(f"Crawler wrap failed: {exc!r}", "WARNING")

    return placed