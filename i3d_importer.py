"""
i3d_importer.py — FS25 i3d Importer for Maya 2022

把 Farming Simulator 22/25 的 .i3d 场景导入 Maya:几何、层级、变换、材质、
灯光、相机、样条、地形,以及 MergeGroup / MergeChildren / Skin。

不需要回导,不包含 store config / wheel / crawler / debug 材质。

依赖 i3d/ 目录下 8 个原样复用的模块(从 Blender 插件拷贝)。

用法:
    import maya.cmds as cmds
    cmds.loadPlugin("i3d_importer")
    cmds.fs25ImportI3D(
        "path/to/vehicle.i3d",
        "C:/Program Files/Farming Simulator 2025",   ← 游戏根目录,不要加 /data
    )

    # 或从 Maya 菜单 (需要插件加载):
    #   FS25 i3d > Import i3d...
"""

import os
import re
import sys
import uuid
import traceback
from pathlib import Path

import maya.api.OpenMaya as om2
import maya.cmds as cmds


# 当前这次导入的开关(模块级;Maya 单线程,导入期间不会被并发写)。
# 在 import_i3d() 开头按传入参数设置,_build_node() 里读。
_current_import_options = {
    'import_lights': False,
    'import_cameras': False,
    'import_wheels': True,
    'import_crawlers': True,
}


# --- i3d 模块导入 ---

from i3d import (
    i3d_xml_parser,
    i3d_shapes_reader,
    i3d_shapes_models,
    i3d_shapes_to_meshdata,
    i3d_shader_parser,
    i3d_material_templates,
    i3d_wheel_resolver,
    i3d_reference_loader,
    i3d_crawler_loader,
)


# ============================================================
# Section 1: Constants
# ============================================================

_LIGHT_TYPE_MAP = {
    'directional': 'directionalLight',
    'point': 'pointLight',
    'spot': 'spotLight',
}

_TERRAIN_LOD_SEGMENTS = {
    'FULL': None,       # 用 heightmap 的 width - 1
    'HALF': 'half',
    'QUARTER': 'quarter',
    'OFF': None,
}

# FS25 default terrain base color (sRGB #343A1D → linear)
_DEFAULT_TERRAIN_BASE_COLOR = (0.03434, 0.042311, 0.012286)

# ============================================================
# Collision (cdt) 材质配置 — 参考 snowrunner
# 占位材质(lambert1/default/无贴图无颜色)或完全无材质的 mesh
# 将被当作碰撞体,赋橙色半透明材质。
# ============================================================
_COLLISION_MATERIAL_NAME = "FS25_Collision"
_COLLISION_COLOR = (1.0, 0.30, 0.05)
_COLLISION_TRANSPARENCY = 0.35

# i3d 里"没意义的占位材质"常见名字(小写后匹配)
_PLACEHOLDER_MATERIAL_NAMES_LOWER = {
    'lambert1', 'lambert1_shader', 'default', 'default_mat',
    'unnamedmaterial', 'material', 'material.001', 'material.002',
}

# 只在第一次没有 Arnold 时提示一次,避免每个材质刷屏
_arnold_warning_logged = False

# 纹理缺失计数：用可变容器，避免函数内 global 重绑定
_TEXTURE_MISSING = {'count': 0}

# 这些纹理在游戏里是"可选/共享默认"资源，缺失时只报 DEBUG，不计警告
_OPTIONAL_TEXTURE_BASENAMES = {
    'default_normal.png', 'default_normal.dds',
    'white_diffuse.png', 'white_diffuse.dds',
    'default_diffuse.png', 'default_diffuse.dds',
    'default_specular.png', 'default_specular.dds',
}

# ============================================================
# Section 2: Utils
# ============================================================

def _make_logger(log_func):
    def _log(msg, level='INFO'):
        prefix = {
            'INFO': '', 'WARNING': '⚠ ', 'ERROR': '✗ ', 'DEBUG': '· ',
        }.get(level, '')
        line = f"[FS25 i3d] {prefix}{msg}"
        if log_func:
            try:
                log_func(line)
            except Exception:
                print(line)
        else:
            print(line)
        if level == 'WARNING' and cmds is not None:
            try:
                cmds.warning(line)
            except Exception:
                pass
        elif level == 'ERROR' and cmds is not None:
            try:
                cmds.error(line)
            except Exception:
                pass
    return _log


_ILLEGAL_MAYA_NAME_CHARS = re.compile(r'[^A-Za-z0-9_]')


def _safe_name(name):
    """把 i3d 名字转成 Maya 合法名字。过滤所有非 [A-Za-z0-9_] 字符。"""
    if not name:
        return "node"
    name = str(name)
    name = _ILLEGAL_MAYA_NAME_CHARS.sub('_', name)
    name = name.strip('_')
    if not name:
        return "node"
    if name[0].isdigit():
        name = '_' + name
    return name[:200]


def _add_attr(node, long_name, value):
    """给 Maya 节点加一个属性并设值。node 必须是完整路径或唯一名字。"""
    if not node or not cmds.objExists(node):
        return
    try:
        if not cmds.attributeQuery(long_name, node=node, exists=True):
            if isinstance(value, bool):
                cmds.addAttr(node, longName=long_name, attributeType='bool')
            elif isinstance(value, int):
                cmds.addAttr(node, longName=long_name, attributeType='long')
            elif isinstance(value, float):
                cmds.addAttr(node, longName=long_name, attributeType='double')
            else:
                cmds.addAttr(node, longName=long_name, dataType='string')
        if isinstance(value, str):
            cmds.setAttr(f"{node}.{long_name}", value, type='string')
        else:
            cmds.setAttr(f"{node}.{long_name}", value)
    except Exception:
        pass


def _resolve_filepath(filename, i3d_dir, fs25_data_base):
    if not filename:
        return None

    if filename.startswith('$'):
        if filename.startswith('$mod/'):
            candidate = Path(i3d_dir) / filename[len('$mod/'):]
        elif not fs25_data_base:
            # 没设置游戏目录,$data/ 无法解析 -> 静默返回 None
            return None
        else:
            if filename.startswith('$data/'):
                rest = filename[len('$data/'):]
            else:
                # 其他 $xxx/ 前缀：保守退化为去掉前缀
                rest = filename[1:].lstrip('/\\')
            base = Path(fs25_data_base)
            # 兼容两种传入：游戏根目录（需要拼 data/）或 data 目录本身
            if base.name.lower() == 'data':
                candidate = base / rest
            else:
                candidate = base / 'data' / rest
    else:
        p = Path(filename)
        candidate = p if p.is_absolute() else (Path(i3d_dir) / filename)

    # 兼容 png <-> dds：i3d 里常写 .png，但实际资源是 .dds
    for try_ext in ('.dds', '.png'):
        alt = candidate.with_suffix(try_ext)
        if alt.exists():
            return alt
    if candidate.exists():
        return candidate
    return None


def _has_any_shape_nodes(node):
    if node.kind == 'Shape':
        return True
    return any(_has_any_shape_nodes(c) for c in node.children)

def _hsv_to_rgb(h, s, v):
    if s <= 0.0:
        return (v, v, v)
    h = h % 1.0
    i = int(h * 6.0)
    f = h * 6.0 - i
    p = v * (1.0 - s)
    q = v * (1.0 - s * f)
    t = v * (1.0 - s * (1.0 - f))
    i %= 6
    if i == 0: return (v, t, p)
    if i == 1: return (q, v, p)
    if i == 2: return (p, v, t)
    if i == 3: return (p, q, v)
    if i == 4: return (t, p, v)
    return (v, p, q)


def _color_for_name(name, index=0):
    h = 0
    for ch in (name or ""):
        h = (h * 131 + ord(ch)) & 0xFFFFFFFF
    hue = ((h % 360) / 360.0 + index * 0.137) % 1.0
    return _hsv_to_rgb(hue, 0.65, 0.85)

def _find_sibling_xml(i3d_path):
    """给 i3d 路径，返回同目录同名 .xml 的绝对路径；找不到返回 None。

    Windows 路径大小写不敏感，直接拼通常能命中；额外做一次目录扫描兜底
    （应对某些文件系统/手动改名的大小写差异）。
    """
    if not i3d_path:
        return None
    p = i3d_path.strip().strip('"').strip("'")
    if not p or not p.lower().endswith('.i3d'):
        return None
    d = os.path.dirname(p)
    stem = os.path.splitext(os.path.basename(p))[0]
    if not d or not stem:
        return None

    direct = os.path.join(d, stem + ".xml")
    if os.path.isfile(direct):
        return direct

    try:
        stem_low = stem.lower()
        for fn in os.listdir(d):
            base, ext = os.path.splitext(fn)
            if ext.lower() == ".xml" and base.lower() == stem_low:
                return os.path.join(d, fn)
    except OSError:
        pass
    return None


# ---- Collision (cdt) 辅助:占位材质判定 + 橙色材质 ----

_collision_sg_cache = None


def _is_placeholder_material(mat_attrs):
    """判定一个 i3d 材质是否是"占位/无信息"材质(应对 cdt 碰撞体)。

    返回 True 的条件(任一):
      1. 材质名为 lambert1 / default / UnnamedMaterial 等常见占位名
      2. 材质完全没有视觉信息:没有贴图、没有 diffuseColor、没有 custommap

    这类材质通常是 i3d 里的物理碰撞体(cdt),在 GE 里不可见,
    导入 Blender/Maya 后应该用橙色特别标记,而不是全绿/全灰。
    """
    if not mat_attrs:
        return True
    name = str(mat_attrs.get('name', '')).strip().lower()
    if name in _PLACEHOLDER_MATERIAL_NAMES_LOWER:
        return True
    has_texture = mat_attrs.get('_texture_fileId') is not None
    has_normal = mat_attrs.get('_normalmap_fileId') is not None
    has_diffuse = bool(mat_attrs.get('diffuseColor'))
    has_custommap = bool(mat_attrs.get('_custommaps'))
    if not (has_texture or has_normal or has_diffuse or has_custommap):
        return True
    return False


def _get_collision_material(log):
    """获取/创建 FS25 橙色碰撞体材质(SG + shader,单例缓存)。

    参考 snowrunner 的 MaterialBuilder.get_collision()。
    返回 SG 名(str)或 None。
    """
    global _collision_sg_cache
    if _collision_sg_cache and cmds.objExists(_collision_sg_cache):
        return _collision_sg_cache

    global _arnold_warning_logged
    shader_type = 'standardSurface'
    if not cmds.pluginInfo('mtoa', query=True, loaded=True):
        shader_type = 'phong'

    shader = _acquire_shader(shader_type,
                              f"{_COLLISION_MATERIAL_NAME}_shader")
    if shader is None:
        log(f"Collision material shader creation failed", 'WARNING')
        return None

    sg = _ensure_shading_group(f"{_COLLISION_MATERIAL_NAME}_SG", shader)
    if sg is None:
        log(f"Collision material SG creation failed", 'WARNING')
        return None

    r, g, b = _COLLISION_COLOR
    try:
        if cmds.attributeQuery('color', node=shader, exists=True):
            cmds.setAttr(f"{shader}.color", r, g, b, type='double3')
        if cmds.attributeQuery('baseColor', node=shader, exists=True):
            cmds.setAttr(f"{shader}.baseColor", r, g, b, type='double3')
        if cmds.attributeQuery('transparency', node=shader, exists=True):
            t = _COLLISION_TRANSPARENCY
            cmds.setAttr(f"{shader}.transparency", t, t, t, type='double3')
        if cmds.attributeQuery('opacity', node=shader, exists=True):
            o = 1.0 - _COLLISION_TRANSPARENCY
            cmds.setAttr(f"{shader}.opacity", o, o, o, type='double3')
    except Exception as e:
        log(f"Collision material color setup failed: {e!r}", 'WARNING')

    _collision_sg_cache = sg
    return sg


def _should_hide_for_visibility(node):
    """返回该节点是否应被隐藏到 Maya 场景。

    判定依据：
      - visibility="false"/"0"/"no" → True
        i3d 语义：这个 DAG 节点（及其子树）整体不可见

    注意：
      - nonRenderable="true" **不**作为隐藏依据
        i3d 语义是"这个 shape 自己的 mesh 不参与渲染"，子节点照常渲染。
        把 transform 的 visibility 设 0 会连带隐藏所有子节点——这正是
        at5105 这类 external shapes + compound collision shape 的 mod 车
        导入后整车消失的根因。
        这类 shape 自身 mesh 的隐藏由 _build_mesh 处理（见 _build_mesh 末尾）。
    """
    raw = node.raw_attrs or {}
    vis = str(raw.get('visibility', 'true')).strip().lower()
    if vis in ('false', '0', 'no'):
        return True
    return False


# ============================================================
# Section 3: Transform & attributes
# ============================================================

def _create_transform(name, parent=None):
    """创建 transform,返回完整路径(防止不同 parent 下同名导致 cmds 歧义)。"""
    safe = _safe_name(name)
    if parent:
        obj = cmds.createNode('transform', name=safe, parent=parent)
    else:
        obj = cmds.createNode('transform', name=safe)
    longs = cmds.ls(obj, long=True)
    return longs[0] if longs else obj


def _apply_transform(obj, node):
    """i3d 是 Y-up,Maya 也是 Y-up → 直接搬,不需要轴转换。"""
    try:
        tx, ty, tz = node.translation
        cmds.setAttr(f"{obj}.translate", tx, ty, tz, type='double3')
        rx, ry, rz = node.rotation
        cmds.setAttr(f"{obj}.rotate", rx, ry, rz, type='double3')
        cmds.setAttr(f"{obj}.rotateOrder", 0)  # XYZ
        sx, sy, sz = node.scale
        cmds.setAttr(f"{obj}.scale", sx, sy, sz, type='double3')
    except Exception:
        pass


def _apply_attributes(obj, node, node_path, import_id, log):
    """在 Maya 节点上存关键 i3d 元数据。不做 I3D_* 镜像、不存无关键。"""
    _add_attr(obj, 'i3d_kind', node.kind)
    _add_attr(obj, 'i3d_import_id', import_id)
    if node_path:
        _add_attr(obj, 'i3d_node_path', node_path)
    if node.nodeId is not None:
        _add_attr(obj, 'i3d_nodeId', int(node.nodeId))

    raw = node.raw_attrs or {}

    # 可见性(原始值,供后续过滤)
    vis = str(raw.get('visibility', 'true')).strip().lower()
    _add_attr(obj, 'i3d_orig_visible', vis not in ('false', '0', 'no'))

    # 碰撞体标记
    if str(raw.get('collision', 'false')).lower() in ('true', '1'):
        _add_attr(obj, 'i3d_collision', True)

    # lodDistance -> i3d_lod1/2/3 + i3d_lod
    if 'lodDistance' in raw:
        parts = str(raw['lodDistance']).split()
        try:
            floats = [float(x) for x in parts[1:]]
        except ValueError:
            floats = []
        if floats:
            _add_attr(obj, 'i3d_lod', True)
            for i, v in enumerate(floats[:3], 1):
                _add_attr(obj, f'i3d_lod{i}', v)

    # Shape 特有
    if node.kind == 'Shape' and node.shapeId is not None:
        _add_attr(obj, 'i3d_shapeId', int(node.shapeId))
        if 'skinBindNodeIds' in raw:
            _add_attr(obj, 'i3d_skinBindNodeIds_raw', str(raw['skinBindNodeIds']))

    # ReferenceNode 元数据
    if node.kind == 'ReferenceNode':
        rid = raw.get('referenceId')
        if rid:
            try:
                _add_attr(obj, 'i3d_referenceId', int(rid))
            except ValueError:
                pass


# ============================================================
# Section 4: Mesh building
# ============================================================

def _build_mesh(shape, node, parent, scene, material_cache, image_cache,
                i3d_dir, fs25_data_base, log):
    """用 MFnMesh 构建 mesh。返回 transform 的完整路径。

    碰撞体也创建完整 mesh(只是跳过 UV/法线/顶点色,材质赋橙色),
    绝不提前返回,避免 mesh 丢失。
    """
    transform = _create_transform(node.name, parent)

    md = i3d_shapes_to_meshdata.shape_to_mesh_data(shape, name=node.name)
    if not md.vertices or not md.faces:
        log(f"Mesh '{node.name}': no geometry, empty transform created", 'WARNING')
        return transform

    nv = len(md.vertices)

    # ---- 判定碰撞体（收紧版，避免误判 LOD / shadowFocusBox 等）----
    node_name_lower = (node.name or '').lower()
    raw = node.raw_attrs or {}
    non_renderable = str(raw.get('nonRenderable', 'false')).lower() in ('true', '1')
    is_terrain_decal = str(raw.get('terrainDecal', 'false')).lower() in ('true', '1')
    is_collision = (
        'cdt_' in node_name_lower
        or '_cdt' in node_name_lower
        or (non_renderable and not is_terrain_decal
            and str(raw.get('compound', 'false')).lower() in ('true', '1'))
    )

    # 过滤无效三角形,同步过滤 face_subsets(索引必须一一对应)
    faces = []
    face_subsets_filtered = []
    invalid_count = 0
    for fi, f in enumerate(md.faces):
        i1, i2, i3 = int(f[0][0]), int(f[1][0]), int(f[2][0])
        if 0 <= i1 < nv and 0 <= i2 < nv and 0 <= i3 < nv \
                and i1 != i2 and i2 != i3 and i1 != i3:
            faces.append((i1, i2, i3))
            face_subsets_filtered.append(
                md.face_subsets[fi] if fi < len(md.face_subsets) else 0
            )
        else:
            invalid_count += 1

    if invalid_count:
        log(f"Mesh '{node.name}': filtered {invalid_count} invalid triangle(s)", 'INFO')
    if not faces:
        log(f"Mesh '{node.name}': no valid faces, empty transform created", 'WARNING')
        return transform

    # ---- 创建 mesh（碰撞体也走这里，保证几何存在）----
    points = om2.MPointArray()
    points.setLength(nv)
    for i in range(nv):
        v = md.vertices[i]
        points[i] = om2.MPoint(float(v[0]), float(v[1]), float(v[2]))

    counts = om2.MIntArray()
    counts.setLength(len(faces))
    for i in range(len(faces)):
        counts[i] = 3

    connects = om2.MIntArray()
    connects.setLength(len(faces) * 3)
    k = 0
    for f in faces:
        connects[k] = f[0]
        connects[k + 1] = f[1]
        connects[k + 2] = f[2]
        k += 3

    transform_long = cmds.ls(transform, long=True)[0]
    sel = om2.MSelectionList()
    sel.add(transform_long)
    transform_mobj = sel.getDependNode(0)

    fn_mesh = om2.MFnMesh()
    try:
        fn_mesh.create(points, counts, connects, parent=transform_mobj)
    except Exception as e:
        log(f"MFnMesh.create failed for '{node.name}' "
            f"(v={nv}, f={len(faces)}): {e!r}", 'ERROR')
        return transform

    mesh_full_path = fn_mesh.fullPathName()

    # ---- UV（碰撞体跳过）----
    if md.uvs and not is_collision:
        try:
            u_array = om2.MFloatArray()
            v_array = om2.MFloatArray()
            for i in range(nv):
                if i < len(md.uvs):
                    u, v = md.uvs[i]
                else:
                    u, v = 0.0, 0.0
                u_array.append(float(u))
                v_array.append(float(v))

            uv_sets = fn_mesh.getUVSetNames()
            if "map1" in uv_sets:
                uv_name = "map1"
            elif uv_sets:
                uv_name = uv_sets[0]
            else:
                fn_mesh.createUVSet("map1")
                uv_name = "map1"

            fn_mesh.setUVs(u_array, v_array, uv_name)

            face_counts = om2.MIntArray()
            face_counts.setLength(len(faces))
            for i in range(len(faces)):
                face_counts[i] = 3

            face_uv_ids = om2.MIntArray()
            face_uv_ids.setLength(len(faces) * 3)
            k = 0
            for f in faces:
                face_uv_ids[k] = f[0]
                face_uv_ids[k + 1] = f[1]
                face_uv_ids[k + 2] = f[2]
                k += 3

            fn_mesh.assignUVs(face_counts, face_uv_ids, uv_name)

            try:
                cmds.polyUVSet(mesh_full_path, currentUVSet=True, uvSet=uv_name)
            except Exception:
                pass
        except Exception as e:
            log(f"UV assign failed on '{node.name}': {e!r}", 'WARNING')

    # ---- 顶点色（碰撞体跳过）----
    if md.vertex_colors and len(md.vertex_colors) == nv and not is_collision:
        try:
            colors = om2.MColorArray()
            for (r, g, b, a) in md.vertex_colors:
                colors.append(om2.MColor([float(r), float(g), float(b), float(a)]))
            fn_mesh.setVertexColors(colors, list(range(nv)))
        except Exception as e:
            log(f"Vertex colors failed on '{node.name}': {e!r}", 'WARNING')

    # ---- 法线（碰撞体跳过）----
    if md.normals and len(md.normals) == nv and not is_collision:
        try:
            n_array = om2.MFloatVectorArray()
            n_array.setLength(nv)
            for i in range(nv):
                nx, ny, nz = md.normals[i]
                n_array[i] = om2.MFloatVector(float(nx), float(ny), float(nz))
            vids = om2.MIntArray()
            vids.setLength(nv)
            for i in range(nv):
                vids[i] = i
            fn_mesh.setVertexNormals(n_array, vids)
            if nv <= 2000:
                try:
                    cmds.polyNormalPerVertex(mesh_full_path, freeze=True)
                except Exception:
                    pass
        except Exception as e:
            log(f"Normals failed on '{node.name}': {e!r}", 'WARNING')

    # ---- 材质分配 ----
    if is_collision:
        # 碰撞体：强制橙色，不走 _assign_materials
        coll_sg = _get_collision_material(log)
        if coll_sg:
            try:
                cmds.sets(mesh_full_path, edit=True, forceElement=coll_sg)
                log(f"Collision mesh: {node.name}", 'DEBUG')
            except Exception as e:
                log(f"Collision assign failed on '{node.name}': {e!r}", 'WARNING')
    elif node.materialIds:
        _assign_materials(
            transform, mesh_full_path, node.materialIds, face_subsets_filtered,
            scene, material_cache, image_cache, i3d_dir, fs25_data_base, log,
        )

    # ---- nonRenderable shape：自身 mesh 隐藏，但 transform 保持可见 ----
    # i3d 语义：nonRenderable shape 自己的 mesh 不参与渲染（常见于 compound
    # collision container），但子节点照常渲染。不能隐藏 transform，
    # 否则 wheels/cameras/lights/movingParts 等子节点会连带消失。
    if non_renderable and not is_terrain_decal:
        try:
            cmds.setAttr(f"{mesh_full_path}.visibility", 1)
            log(f"NonRenderable mesh hidden (transform kept visible): "
                f"{node.name}", 'DEBUG')
        except Exception as e:
            log(f"NonRenderable mesh hide failed on '{node.name}': {e!r}",
                'WARNING')

    return transform


def _faces_to_components(mesh_name, face_indices):
    """把面索引列表压成 Maya 范围字符串。"""
    if not face_indices:
        return ""
    faces = sorted(set(face_indices))
    parts = []
    start = prev = faces[0]
    for f in faces[1:]:
        if f == prev + 1:
            prev = f
        else:
            if start == prev:
                parts.append(f"{mesh_name}.f[{start}]")
            else:
                parts.append(f"{mesh_name}.f[{start}:{prev}]")
            start = prev = f
    if start == prev:
        parts.append(f"{mesh_name}.f[{start}]")
    else:
        parts.append(f"{mesh_name}.f[{start}:{prev}]")
    return " ".join(parts)


def _assign_materials(transform, mesh_name, material_ids, face_subsets,
                      scene, material_cache, image_cache,
                      i3d_dir, fs25_data_base, log):
    """按 face_subsets 把面分配到不同 shading group。mesh_name 必须是完整路径。"""

    # 完全没有 materialId 的 mesh(常见于 cdt 碰撞体)-> 整个赋碰撞材质
    if not material_ids:
        coll = _get_collision_material(log)
        if coll:
            try:
                cmds.sets(mesh_name, edit=True, forceElement=coll)
                log(f"Mesh without materialIds → collision orange: "
                    f"{mesh_name.split('|')[-1]}", 'DEBUG')
            except Exception as e:
                log(f"Collision assign failed on {mesh_name}: {e!r}", 'WARNING')
        return

    sgs = []
    for mid in material_ids:
        sg = _get_or_create_material(
            mid, scene, material_cache, image_cache,
            i3d_dir, fs25_data_base, log,
        )
        sgs.append(sg)   # sg 是 str 或 None

    if not sgs:
        return

    # 单材质 -> 整 mesh assign
    if len(sgs) == 1 or not face_subsets:
        if sgs[0]:
            try:
                cmds.sets(mesh_name, edit=True, forceElement=sgs[0])
            except Exception as e:
                log(f"Material assign failed on {mesh_name} (single SG): {e!r}",
                    'WARNING')
        return

    # 面数 clamp,防止越界
    try:
        n_polys = cmds.polyEvaluate(mesh_name, face=True)
    except Exception:
        n_polys = len(face_subsets)

    faces_by_slot = {}
    for face_idx, slot in enumerate(face_subsets):
        if face_idx >= n_polys:
            break
        faces_by_slot.setdefault(slot, []).append(face_idx)

    n_sgs = len(sgs)
    for slot_idx, face_indices in faces_by_slot.items():
        if slot_idx >= n_sgs:
            slot_idx = n_sgs - 1   # clamp 到最后一个有效 SG
        if not sgs[slot_idx]:
            continue
        comp_str = _faces_to_components(mesh_name, face_indices)
        if not comp_str:
            continue
        try:
            cmds.sets(comp_str, edit=True, forceElement=sgs[slot_idx])
        except Exception as e:
            log(f"Material assign failed on {mesh_name} (slot {slot_idx}, "
                f"{len(face_indices)} face(s)): {e!r}", 'WARNING')


def _instance_mesh(src_transform, new_name, parent):
    """用 instance 复用 mesh 数据。返回完整路径(避免短名歧义)。"""
    try:
        inst = cmds.instance(src_transform, name=_safe_name(new_name))[0]
        longs = cmds.ls(inst, long=True)
        if longs:
            inst = longs[0]
        if parent:
            try:
                inst = cmds.parent(inst, parent, relative=True)[0]
                longs = cmds.ls(inst, long=True)
                if longs:
                    inst = longs[0]
            except Exception:
                pass
        return inst
    except Exception:
        return None


# ============================================================
# Section 5: Material building
# ============================================================

def _get_or_create_material(material_id, scene, material_cache,
                             image_cache, i3d_dir, fs25_data_base, log):
    # 1. 获取源数据
    mat_attrs = scene.materials.get(material_id, {})
    if not mat_attrs:
        return None

    mat_name = _safe_name(mat_attrs.get('name', f'i3d_mat_{material_id}'))

    # 2. 辅助函数：把 fileId 解析成"真实文件标识"。
    # 关键：必须解析成最终文件路径，否则同一贴图的不同写法
    # ($data/... vs res/...，或 .png vs .dds) 会算出不同指纹，
    # 导致 _get_or_create_material 判不出重复，出现多个 SG。
    def _get_real_path(fid):
        if not fid:
            return ""
        raw = scene.files.get(fid)
        if not raw:
            return ""
        resolved = _resolve_filepath(raw, i3d_dir, fs25_data_base)
        if resolved is not None:
            return str(resolved).replace("\\", "/").lower()
        # 解析失败（文件可能缺失）：退回归一化原始路径，
        # 至少去掉 $data/ $mod/ 前缀差异，避免写法不同导致误判。
        norm = raw.replace("\\", "/").lower()
        for prefix in ("$data/", "$mod/"):
            if norm.startswith(prefix):
                norm = norm[len(prefix):]
                break
        return norm

    # 3. 生成基于"真实文件路径"的指纹
    fp_parts = []

    # 贴图路径（这是决定外观的唯一因素）
    for k in ('_texture_fileId', '_normalmap_fileId', '_glossmap_fileId'):
        fid = mat_attrs.get(k)
        fp_parts.append(f"{k}:{_get_real_path(fid)}")

    # 保留透明混合（有些贴图带 Alpha 通道，不混合会导致错误）
    fp_parts.append(f"alpha:{mat_attrs.get('alphaBlending', '')}")

    # 只有真正影响静态外观的 shader 变体才区分材质；
    # 其他变体（如普通 decal 的变体名差异）合并，避免重复材质爆炸。
    _IMPORTANT_VARIANTS = {
        'rim', 'rim_numberOfStatics', 'colorMask',
        'rimDual', 'hubDual', 'tire', 'tireDual',
    }
    var = str(mat_attrs.get('customShaderVariation', '') or '')
    fp_parts.append(f"var:{var if var in _IMPORTANT_VARIANTS else ''}")

    # diffuseColor 仅在没有贴图时决定外观；有贴图时通常被贴图覆盖。
    # 为了和材质扫描器的判断一致，无论有无贴图都写入指纹。
    diff = mat_attrs.get('diffuseColor')
    fp_parts.append(f"diff:{str(diff).strip() if diff else ''}")

    fingerprint = "|".join(str(p) for p in fp_parts)

    # 4. 查缓存：如果这个内容指纹已经存在，直接复用那个 SG
    if fingerprint in material_cache:
        sg = material_cache[fingerprint]
        material_cache[material_id] = sg
        return sg

    # 5. 没找到，创建新材质
    sg = _build_material(
        mat_attrs, scene, image_cache, i3d_dir, fs25_data_base, log, mat_name
    )
    
    # 6. 记录缓存
    if sg:
        material_cache[fingerprint] = sg
        material_cache[material_id] = sg
        
    return sg

def _acquire_shader(shader_type, name):
    """获取或创建 shader(snowrunner 风格:不传 name,先建后 rename)。"""
    safe = _safe_name(name)
    if cmds.objExists(safe):
        if cmds.nodeType(safe) == shader_type:
            return safe
        safe = safe + "#"
    try:
        return cmds.shadingNode(shader_type, asShader=True, name=safe)
    except Exception:
        try:
            return cmds.shadingNode(shader_type, asShader=True, name=safe + "#")
        except Exception:
            return None


def _ensure_shading_group(sg_name, shader):
    """获取或创建 shading group(snowrunner 风格:先匿名建,再 rename)。"""
    if cmds.objExists(sg_name):
        sg = sg_name
    else:
        sg_result = cmds.sets(renderable=True, noSurfaceShader=True,
                              empty=True)
        # cmds.sets 返回 str[];cmds.rename 接受它并返回 str
        try:
            sg = cmds.rename(sg_result, _safe_name(sg_name))
        except Exception:
            try:
                sg = cmds.rename(sg_result, _safe_name(sg_name) + "#")
            except Exception:
                sg = sg_result[0] if isinstance(sg_result, (list, tuple)) else sg_result
    try:
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader",
                         force=True)
    except Exception as e:
        print(f"[FS25 i3d] connectAttr failed {shader}.outColor -> "
              f"{sg}.surfaceShader: {e!r}")
    return sg


def _build_material(mat_attrs, scene, image_cache, i3d_dir,
                    fs25_data_base, log, mat_name):
    """构建 Maya 材质(snowrunner 风格)。"""
    # 占位材质(lambert1/default/完全无数据)-> 当作 cdt,用橙色碰撞材质
    if _is_placeholder_material(mat_attrs):
        log(f"Material '{mat_name}' is a placeholder — using collision orange", 'DEBUG')
        return _get_collision_material(log)

    # 检查是否在 Maya 里已经存在同名材质（应对同一场景重复导入的情况）
    expected_sg_name = f"{mat_name}_SG"
    if cmds.objExists(expected_sg_name):
        return expected_sg_name

    # 选择 shader 类型
    global _arnold_warning_logged
    shader_type = 'standardSurface'
    if not cmds.pluginInfo('mtoa', query=True, loaded=True):
        shader_type = 'phong'
        if not _arnold_warning_logged:
            log("Arnold (mtoa) not loaded — falling back to 'phong' for all "
                "materials. Enable Arnold in Plug-in Manager for better "
                "material fidelity.", 'WARNING')
            _arnold_warning_logged = True

    shader = _acquire_shader(shader_type, f"{mat_name}_shader")
    if shader is None:
        log(f"Material '{mat_name}' shader creation failed", 'ERROR')
        return None

    sg = _ensure_shading_group(f"{mat_name}_SG", shader)
    if sg is None:
        log(f"Material '{mat_name}' SG creation failed", 'ERROR')
        return None

    # --- baseColor / opacity ---
    if cmds.attributeQuery('baseColor', node=shader, exists=True) \
            or cmds.attributeQuery('color', node=shader, exists=True):
        try:
            _wire_base_color(shader, sg, mat_attrs, scene, image_cache,
                             i3d_dir, fs25_data_base, log,
                             fallback_color=_color_for_name(mat_name))
        except Exception as e:
            log(f"BaseColor wiring failed on '{mat_name}': {e!r}", 'WARNING')

    if '_normalmap_fileId' in mat_attrs:
        try:
            _wire_normal(shader, mat_attrs, scene, image_cache,
                         i3d_dir, fs25_data_base, log)
        except Exception as e:
            log(f"Normal wiring failed on '{mat_name}': {e!r}", 'WARNING')

    if '_glossmap_fileId' in mat_attrs:
        try:
            _wire_glossmap(shader, mat_attrs, scene, image_cache,
                           i3d_dir, fs25_data_base, log)
        except Exception as e:
            log(f"Glossmap wiring failed on '{mat_name}': {e!r}", 'WARNING')

    try:
        _wire_emissive(shader, mat_attrs, scene, image_cache,
                       i3d_dir, fs25_data_base, log)
    except Exception as e:
        log(f"Emissive wiring failed on '{mat_name}': {e!r}", 'WARNING')

    return sg


def _load_image_node(file_id, mat_attrs, scene, image_cache,
                     i3d_dir, fs25_data_base, log, non_color=False,
                     label=None):
    """创建 file 节点并把对应贴图加载进去。返回 file 节点名或 None。"""
    path_str = scene.files.get(file_id)
    if not path_str:
        return None
    resolved = _resolve_filepath(path_str, i3d_dir, fs25_data_base)
    if resolved is None:
        name_low = os.path.basename(path_str).lower()
        if name_low in _OPTIONAL_TEXTURE_BASENAMES:
            log(f"Optional texture missing (skipped): {path_str}", 'DEBUG')
        else:
            _TEXTURE_MISSING['count'] += 1
            log(f"Texture missing: {path_str}", 'WARNING')
        return None

    cache_key = (str(resolved), non_color)
    if cache_key in image_cache:
        return image_cache[cache_key]

    try:
        # 不加 isColorManaged:该参数在 Maya 2022 会触发 OCIO 慢查询,
        # 大量小贴图时可能让整个导入慢 10 倍以上
        file_node = cmds.shadingNode('file', asTexture=True)
        cmds.setAttr(f"{file_node}.fileTextureName", str(resolved), type='string')
        if non_color:
            try:
                cmds.setAttr(f"{file_node}.colorSpace", "raw", type="string")
            except Exception:
                pass
        if label:
            try:
                cmds.setAttr(f"{file_node}.label", label, type='string')
            except Exception:
                pass
        image_cache[cache_key] = file_node
        return file_node
    except Exception as e:
        log(f"Texture load failed: {resolved} ({e!r})", 'WARNING')
        return None


def _wire_base_color(shader, sg, mat_attrs, scene, image_cache,
                     i3d_dir, fs25_data_base, log, fallback_color=None):
    # standardSurface 用 baseColor,blinn/lambert/phong 用 color
    if cmds.attributeQuery('baseColor', node=shader, exists=True):
        color_attr = 'baseColor'
    else:
        color_attr = 'color'

    # 1. 尝试贴图
    tex_fid = mat_attrs.get('_texture_fileId')
    if tex_fid is not None:
        file_node = _load_image_node(
            tex_fid, mat_attrs, scene, image_cache,
            i3d_dir, fs25_data_base, log, non_color=False, label='baseMap',
        )
        if file_node:
            try:
                cmds.connectAttr(f"{file_node}.outColor",
                                 f"{shader}.{color_attr}", force=True)
                if cmds.attributeQuery('opacity', node=shader, exists=True):
                    cmds.connectAttr(f"{file_node}.outAlpha",
                                     f"{shader}.opacity", force=True)
                return
            except Exception as e:
                log(f"BaseColor connection failed: {e!r}", 'WARNING')

    # 2. 无贴图 -> 用 diffuseColor 常量
    diffuse = mat_attrs.get('diffuseColor')
    if diffuse:
        parts = str(diffuse).split()
        if len(parts) >= 3:
            try:
                r = float(parts[0])
                g = float(parts[1])
                b = float(parts[2])
                a = float(parts[3]) if len(parts) >= 4 else 1.0
                cmds.setAttr(f"{shader}.{color_attr}", r, g, b, type='double3')
                if a < 1.0 and cmds.attributeQuery('opacity', node=shader, exists=True):
                    cmds.setAttr(f"{shader}.opacity", a, a, a, type='double3')
                return
            except (ValueError, RuntimeError) as e:
                log(f"diffuseColor set failed: {e!r}", 'WARNING')

    # 3. 完全 fallback -> 按材质名哈希生成颜色(避免全绿)
    if fallback_color is None:
        fallback_color = _color_for_name(shader)
    try:
        cmds.setAttr(f"{shader}.{color_attr}",
                     float(fallback_color[0]),
                     float(fallback_color[1]),
                     float(fallback_color[2]),
                     type='double3')
    except Exception:
        pass


def _wire_normal(shader, mat_attrs, scene, image_cache,
                 i3d_dir, fs25_data_base, log):
    fid = mat_attrs.get('_normalmap_fileId')
    file_node = _load_image_node(
        fid, mat_attrs, scene, image_cache,
        i3d_dir, fs25_data_base, log, non_color=True, label='normalMap',
    )
    if file_node is None:
        return
    if not cmds.attributeQuery('normalCamera', node=shader, exists=True):
        return
    try:
        bump = cmds.shadingNode('bump2d', asUtility=True)
        cmds.setAttr(f"{bump}.bumpInterp", 2)
        bd = mat_attrs.get('_normalmap_bumpDepth')
        if bd is not None:
            try:
                cmds.setAttr(f"{bump}.bumpDepth", float(bd))
            except (ValueError, TypeError):
                pass
        cmds.connectAttr(f"{file_node}.outAlpha", f"{bump}.bumpValue", force=True)
        cmds.connectAttr(f"{bump}.outNormal", f"{shader}.normalCamera", force=True)
    except Exception as e:
        log(f"Normal wiring failed: {e!r}", 'WARNING')


def _wire_glossmap(shader, mat_attrs, scene, image_cache,
                   i3d_dir, fs25_data_base, log):
    fid = mat_attrs.get('_glossmap_fileId')
    file_node = _load_image_node(
        fid, mat_attrs, scene, image_cache,
        i3d_dir, fs25_data_base, log, non_color=True, label='glossMap',
    )
    if file_node is None:
        return

    has_roughness = cmds.attributeQuery('specularRoughness', node=shader, exists=True)
    has_eccentricity = cmds.attributeQuery('eccentricity', node=shader, exists=True)
    has_metalness = cmds.attributeQuery('metalness', node=shader, exists=True)

    try:
        if has_roughness or has_eccentricity:
            reverse = cmds.shadingNode('reverse', asUtility=True)
            cmds.connectAttr(f"{file_node}.outColorR",
                             f"{reverse}.inputX", force=True)
            if has_roughness:
                cmds.connectAttr(f"{reverse}.outputX",
                                 f"{shader}.specularRoughness", force=True)
            else:
                cmds.connectAttr(f"{reverse}.outputX",
                                 f"{shader}.eccentricity", force=True)

        if has_metalness:
            cmds.connectAttr(f"{file_node}.outColorB",
                             f"{shader}.metalness", force=True)
    except Exception as e:
        log(f"Glossmap wiring failed: {e!r}", 'WARNING')


def _wire_emissive(shader, mat_attrs, scene, image_cache,
                   i3d_dir, fs25_data_base, log):
    for cm in mat_attrs.get('_custommaps', []):
        if cm.get('name') == 'mEmissiveMap':
            try:
                fid = int(cm.get('fileId'))
            except (TypeError, ValueError):
                return
            file_node = _load_image_node(
                fid, mat_attrs, scene, image_cache,
                i3d_dir, fs25_data_base, log, non_color=False,
                label='emissiveMap',
            )
            if file_node is None:
                return
            try:
                if cmds.attributeQuery('emissionColor', node=shader, exists=True):
                    cmds.connectAttr(f"{file_node}.outColor",
                                     f"{shader}.emissionColor", force=True)
                    if cmds.attributeQuery('emission', node=shader, exists=True):
                        cmds.setAttr(f"{shader}.emission", 1.0)
                elif cmds.attributeQuery('incandescence', node=shader, exists=True):
                    cmds.connectAttr(f"{file_node}.outColor",
                                     f"{shader}.incandescence", force=True)
            except Exception:
                pass
            return


# ============================================================
# Section 6: Light / Camera / Curve
# ============================================================

def _create_light(node, parent, log):
    raw = node.raw_attrs or {}
    i3d_type = raw.get('type', 'directional')
    maya_type = _LIGHT_TYPE_MAP.get(i3d_type, 'directionalLight')
    safe_name = _safe_name(node.name)

    try:
        # shadingNode(asLight=True) 一步创建 transform + shape,不会自动改 shape 名
        transform = cmds.shadingNode(maya_type, asLight=True)
        try:
            transform = cmds.rename(transform, safe_name)
        except Exception:
            pass
    except Exception as e:
        log(f"Light '{node.name}' creation failed: {e}", 'WARNING')
        return _create_transform(node.name, parent)

    if parent:
        try:
            transform = cmds.parent(transform, parent, relative=True)[0]
        except Exception as e:
            log(f"Light '{node.name}' parent failed: {e}", 'WARNING')

    # 每次 rename / parent 后都要重新查 shape 的完整路径
    shapes = cmds.listRelatives(transform, shapes=True, fullPath=True) or []
    if not shapes:
        log(f"Light '{node.name}': no shape node", 'WARNING')
        longs = cmds.ls(transform, long=True)
        return longs[0] if longs else transform
    light_shape = shapes[0]

    color = raw.get('color')
    if color:
        parts = str(color).split()
        if len(parts) >= 3:
            try:
                r, g, b = float(parts[0]), float(parts[1]), float(parts[2])
                cmds.setAttr(f"{light_shape}.color", r, g, b, type='double3')
            except (ValueError, RuntimeError):
                pass

    shadow = str(raw.get('castShadowMap', 'false')).lower() in ('true', '1')
    if cmds.attributeQuery('useRayTraceShadows', node=light_shape, exists=True):
        try:
            cmds.setAttr(f"{light_shape}.useRayTraceShadows", 1 if shadow else 0)
        except Exception:
            pass

    if maya_type == 'spotLight':
        cone = raw.get('coneAngle')
        if cone:
            try:
                cmds.setAttr(f"{light_shape}.coneAngle", float(cone))
            except (ValueError, RuntimeError):
                pass

    longs = cmds.ls(transform, long=True)
    return longs[0] if longs else transform


def _create_camera(node, parent, log):
    raw = node.raw_attrs or {}
    safe_name = _safe_name(node.name)
    try:
        # 注意:cmds.camera() 返回 (transform, shape),不是 (shape, transform)
        cam_transform, cam_shape = cmds.camera(name=safe_name)
        if parent:
            try:
                cam_transform = cmds.parent(cam_transform, parent, relative=True)[0]
            except Exception:
                pass
    except Exception as e:
        log(f"Camera '{node.name}' creation failed: {e!r}", 'WARNING')
        return _create_transform(node.name, parent)

    fov = raw.get('fov')
    if fov:
        try:
            cmds.setAttr(f"{cam_shape}.focalLength", float(fov))
        except ValueError:
            pass

    near = raw.get('nearClip')
    if near:
        try:
            cmds.setAttr(f"{cam_shape}.nearClipPlane", float(near))
        except ValueError:
            pass

    far = raw.get('farClip')
    if far:
        try:
            cmds.setAttr(f"{cam_shape}.farClipPlane", float(far))
        except ValueError:
            pass

    ortho = str(raw.get('orthographic', 'false')).lower() in ('true', '1')
    if ortho:
        try:
            cmds.setAttr(f"{cam_shape}.orthographic", 1)
            oh = raw.get('orthographicHeight')
            if oh:
                cmds.setAttr(f"{cam_shape}.orthoScale", float(oh))
        except (ValueError, RuntimeError):
            pass

    longs = cmds.ls(cam_transform, long=True)
    return longs[0] if longs else cam_transform


def _create_curve(node, spline, parent, log):
    if not spline.points:
        log(f"Spline '{node.name}': no points", 'WARNING')
        return _create_transform(node.name, parent)

    points = [(p.x, p.y, p.z) for p in spline.points]
    safe = _safe_name(node.name)
    try:
        curve = cmds.curve(p=points, degree=1, name=safe)
        if spline.form_closed:
            try:
                cmds.closeCurve(curve, preserveShape=False, replaceOriginal=True)
            except Exception:
                pass
        if parent:
            try:
                curve = cmds.parent(curve, parent, relative=True)[0]
            except Exception:
                pass
    except Exception as e:
        log(f"Curve '{node.name}' creation failed: {e}", 'WARNING')
        return _create_transform(node.name, parent)

    # 存元数据
    try:
        _add_attr(curve, 'i3d_spline_kind', spline.kind)
        _add_attr(curve, 'i3d_spline_closed', spline.form_closed)
    except Exception:
        pass

    return curve


# ============================================================
# Section 7: Terrain (simplified)
# ============================================================

def _create_terrain(node, parent, scene, i3d_dir, fs25_data_base,
                    terrain_lod, terrain_base_color, log):
    """创建地形平面。DEM 高度暂不应用(见 TODO)。"""
    if terrain_lod == 'OFF':
        log(f"Terrain '{node.name}' skipped (LOD=OFF)")
        return None

    raw = node.raw_attrs or {}
    heightmap_id = raw.get('heightMapId')
    if heightmap_id is None:
        log(f"Terrain '{node.name}': no heightMapId", 'WARNING')
        return _create_transform(node.name, parent)

    try:
        hid = int(heightmap_id)
    except (TypeError, ValueError):
        return _create_transform(node.name, parent)

    hm_path_str = scene.files.get(hid)
    if not hm_path_str:
        log(f"Terrain '{node.name}': heightMapId {hid} not in Files", 'WARNING')
        return _create_transform(node.name, parent)

    hm_path = _resolve_filepath(hm_path_str, i3d_dir, fs25_data_base)
    if hm_path is None:
        log(f"Terrain '{node.name}': heightmap not found", 'WARNING')
        return _create_transform(node.name, parent)

    # 读图像尺寸
    width = height = None
    try:
        img = om2.MImage()
        img.readFromFile(str(hm_path))
        width, height = img.getSize()
    except Exception as e:
        log(f"Terrain '{node.name}': heightmap read failed ({e})", 'WARNING')
        return _create_transform(node.name, parent)

    if not width or not height:
        return _create_transform(node.name, parent)

    try:
        units_per_pixel = float(raw.get('unitsPerPixel', 1.0))
    except (TypeError, ValueError):
        units_per_pixel = 1.0

    world_size = (width - 1) * units_per_pixel

    # LOD 分段数
    segments = {
        'FULL': max(1, width - 1),
        'HALF': max(1, (width - 1) // 2),
        'QUARTER': max(1, (width - 1) // 4),
    }.get(terrain_lod, max(1, (width - 1) // 2))

    safe_name = _safe_name(node.name)
    try:
        plane = cmds.polyPlane(width=world_size, height=world_size,
                               sx=segments, sy=segments,
                               name=safe_name)[0]
        if parent:
            try:
                plane = cmds.parent(plane, parent, relative=True)[0]
            except Exception:
                pass
    except Exception as e:
        log(f"Terrain '{node.name}' polyPlane failed: {e}", 'WARNING')
        return _create_transform(node.name, parent)

    # TODO: 用 om2.MImage.getPixels() 读 DEM 高度,写顶点 Y。
    #       当前只创建平面 — 用于验证地形网格存在且尺寸正确。
    log(f"Terrain '{node.name}': plane {segments + 1}x{segments + 1}, "
        f"{world_size:.0f}m x {world_size:.0f}m (DEM height NOT applied)")

    # 简单材质
    try:
        sg_name = f"{safe_name}_SG"
        if cmds.objExists(sg_name):
            cmds.delete(sg_name)
        sg = cmds.sets(renderable=True, noSurfaceShader=True,
                       empty=True, name=sg_name)
        shader = cmds.shadingNode('lambert', asShader=True,
                                   name=f"{safe_name}_shader")
        r, g, b = terrain_base_color[:3]
        cmds.setAttr(f"{shader}.color", r, g, b, type='double3')
        cmds.connectAttr(f"{shader}.outColor", f"{sg}.surfaceShader", force=True)
        cmds.sets(plane, edit=True, forceElement=sg)
    except Exception:
        pass

    # 元数据
    _add_attr(plane, 'i3d_kind', 'TerrainTransformGroup')
    for k, v in raw.items():
        _add_attr(plane, f'i3d_terrain_{k}', str(v))

    return plane


# ============================================================
# Section 8: Node traversal
# ============================================================

def _build_node(node, parent, scene, node_path, import_id,
                mesh_cache, material_cache, image_cache,
                shape_map, spline_map, shape_id_to_obj,
                i3d_dir, fs25_data_base, terrain_lod, terrain_base_color,
                counts, objects_to_hide, log):
    """递归创建 Maya 节点。"""

    obj = None
    if node.kind == 'Shape':
        obj = _create_shape_node(node, parent, scene, mesh_cache,
                                  material_cache, image_cache,
                                  shape_map, spline_map,
                                  i3d_dir, fs25_data_base, log)
        if obj is not None and node.shapeId is not None:
            shape_id_to_obj[node.shapeId] = obj
        counts['shapes'] += 1
    elif node.kind == 'Light':
        if _current_import_options.get('import_lights', False):
            obj = _create_light(node, parent, log)
            counts['lights'] += 1
        else:
            # 跳过 light 时也跳过它的子节点(i3d 的 light 一般无子级)
            return
    elif node.kind == 'Camera':
        if _current_import_options.get('import_cameras', False):
            obj = _create_camera(node, parent, log)
            counts['cameras'] += 1
        else:
            return
    elif node.kind == 'TerrainTransformGroup':
        obj = _create_terrain(node, parent, scene, i3d_dir, fs25_data_base,
                              terrain_lod, terrain_base_color, log)
        if obj is not None:
            counts['empties'] += 1
    else:
        # TransformGroup / ReferenceNode / Note
        obj = _create_transform(node.name, parent)
        counts['empties'] += 1

    next_parent = parent
    if obj is not None:
        _apply_transform(obj, node)
        _apply_attributes(obj, node, node_path, import_id, log)
        next_parent = obj

        # 1) 根据 visibility/nonRenderable 判定
        if _should_hide_for_visibility(node):
            objects_to_hide.append(obj)

        # 2) 隐藏远距离 LOD (名字匹配 _lod1, _lod2 等)
        import re
        node_name_lower = (node.name or '').lower()
        if re.search(r'[_:]lod([1-9]\d*)$', node_name_lower):
            objects_to_hide.append(obj)

    # 子节点
    for ci, child in enumerate(node.children):
        child_path = f"{node_path}{ci}" if node_path.endswith('>') else f"{node_path}|{ci}"
        _build_node(
            child, parent=next_parent, scene=scene, node_path=child_path,
            import_id=import_id,
            mesh_cache=mesh_cache, material_cache=material_cache,
            image_cache=image_cache, shape_map=shape_map,
            spline_map=spline_map, shape_id_to_obj=shape_id_to_obj,
            i3d_dir=i3d_dir, fs25_data_base=fs25_data_base,
            terrain_lod=terrain_lod, terrain_base_color=terrain_base_color,
            counts=counts, objects_to_hide=objects_to_hide, log=log,
        )


def _create_shape_node(node, parent, scene, mesh_cache, material_cache,
                       image_cache, shape_map, spline_map,
                       i3d_dir, fs25_data_base, log):
    if node.shapeId is None:
        log(f"Shape '{node.name}': no shapeId", 'WARNING')
        return None

    sid = node.shapeId

    # 样条优先
    if sid in spline_map:
        return _create_curve(node, spline_map[sid], parent, log)

    # 网格(mesh 缓存)
    cache_key = (sid, tuple(node.materialIds))
    if cache_key in mesh_cache:
        src = mesh_cache[cache_key]
        return _instance_mesh(src, node.name, parent)

    shape = shape_map.get(sid)
    if shape is None:
        log(f"Shape '{node.name}': shapeId {sid} not in binary", 'WARNING')
        return None

    transform = _build_mesh(
        shape, node, parent, scene, material_cache, image_cache,
        i3d_dir, fs25_data_base, log,
    )
    if transform:
        mesh_cache[cache_key] = transform
    return transform


# ============================================================
# Section 9: Post-processing (Merge / Skin)
# ============================================================

def _get_transform_of(obj):
    """如果 obj 是 shape,返回其 transform;否则 obj 本身。"""
    try:
        if cmds.nodeType(obj) == 'mesh':
            parents = cmds.listRelatives(obj, parent=True)
            return parents[0] if parents else obj
        if cmds.listRelatives(obj, shapes=True):
            return obj  # 已经是 transform
        return obj
    except Exception:
        return obj


def _process_merge_groups(import_id, shape_map, shape_id_to_obj, log):
    """MergeGroup: 按 blend_indices[i][0] 分槽,每槽建独立 mesh。"""
    import re
    for sid, shape in shape_map.items():
        if not shape.is_merge_group:
            continue
        root_name = shape_id_to_obj.get(sid)
        if not root_name or not cmds.objExists(root_name):
            continue

        raw = ""
        try:
            if cmds.attributeQuery('i3d_skinBindNodeIds_raw',
                                    node=root_name, exists=True):
                raw = cmds.getAttr(f"{root_name}.i3d_skinBindNodeIds_raw")
        except Exception:
            pass
        if not raw:
            continue
        try:
            bind_ids = [int(x) for x in str(raw).split() if x.strip()]
        except ValueError:
            continue
        if not bind_ids:
            continue

        # 建 node_id -> transform 映射 (严格限制在当前 import_id 中，防止串车)
        nid_to_obj = {}
        for o in cmds.ls(type='transform', long=True):
            try:
                if cmds.attributeQuery('i3d_nodeId', node=o, exists=True):
                    if cmds.attributeQuery('i3d_import_id', node=o, exists=True):
                        if cmds.getAttr(f"{o}.i3d_import_id") != import_id:
                            continue
                    else:
                        continue
                    nid = cmds.getAttr(f"{o}.i3d_nodeId")
                    nid_to_obj[int(nid)] = o
            except Exception:
                pass

        # 按 blend_indices[i][0] 分槽
        num_slots = len(bind_ids)
        per_slot_verts = [[] for _ in range(num_slots)]
        for v_idx, bi_tuple in enumerate(shape.blend_indices or []):
            slot = bi_tuple[0] if bi_tuple else 0
            if slot >= num_slots:
                slot = 0
            per_slot_verts[slot].append(v_idx)

        # 获取原大网格的材质（继承给拆分后的子网格）
        root_transform = _get_transform_of(root_name)
        base_sg = None
        base_shapes = cmds.listRelatives(root_transform, shapes=True, fullPath=True) or []
        if base_shapes:
            base_sgs = cmds.listConnections(base_shapes[0], type='shadingEngine') or []
            if not base_sgs:
                # 多材质槽时 SG 是按 face 分配的，listConnections 查不到，
                # 改用 listSets 取该 shape 所属的所有 shadingEngine。
                try:
                    sets = cmds.listSets(object=base_shapes[0], type=1) or []
                    base_sgs = [s for s in sets
                                if cmds.nodeType(s) == 'shadingEngine']
                except Exception:
                    base_sgs = []
            if base_sgs:
                base_sg = base_sgs[0]
            log(f"MergeGroup {root_name.split('|')[-1]}: "
                f"base_sg={base_sg}, shapes={len(base_shapes)}", 'DEBUG')
        else:
            log(f"MergeGroup {root_name.split('|')[-1]}: no shapes to inherit",
                'DEBUG')

        # 1. 删除原大网格形状
        # 2. 根据名字判断是 LOD0 还是 LOD1+
        try:
            if base_shapes:
                cmds.delete(base_shapes)
            
            node_short_lower = root_transform.split('|')[-1].lower()
            is_far_lod = bool(re.search(r'[_:]lod([1-9]\d*)$', node_short_lower))
            vis = 0 if is_far_lod else 1
            cmds.setAttr(f"{root_transform}.visibility", vis)
            
            log(f"Cleaned MergeGroup node: {root_name.split('|')[-1]} (visibility={vis})", 'DEBUG')
        except Exception as e:
            log(f"Failed to clean MergeGroup node {root_name}: {e!r}", 'WARNING')

        # 每个槽建 mesh（直接挂在原节点 root_transform 下）
        for slot_idx, verts in enumerate(per_slot_verts):
            if not verts:
                continue
            bind_nid = bind_ids[slot_idx]
            bind_obj = nid_to_obj.get(bind_nid)
            if not bind_obj:
                continue
            
            _build_slot_mesh(
                shape, verts, root_transform, bind_obj,
                slot_idx, import_id, log, base_sg=base_sg,
            )

        # 标记
        _add_attr(root_transform, 'i3d_mergeGroupRoot', True)


def _build_slot_mesh(shape, vert_indices, parent_transform, bind_transform,
                     slot_idx, import_id, log, base_sg=None):
    """从 shape 中构建一个 slot 的 mesh（含 UV、材质继承和正确的相对空间对齐）。"""
    global_to_local = {g: i for i, g in enumerate(vert_indices)}
    positions = [(shape.positions[g].x, shape.positions[g].y,
                  shape.positions[g].z) for g in vert_indices]

    tris = []
    for tri in shape.triangles:
        g1, g2, g3 = tri.p1 - 1, tri.p2 - 1, tri.p3 - 1
        if g1 in global_to_local and g2 in global_to_local and g3 in global_to_local:
            l1 = global_to_local[g1]
            l2 = global_to_local[g2]
            l3 = global_to_local[g3]
            if l1 != l2 and l2 != l3 and l1 != l3:
                tris.append((l1, l2, l3))
    if not tris:
        return

    bind_short = bind_transform.split('|')[-1] if bind_transform else "bone"
    name = f"{bind_short}_slot{slot_idx}"
    
    try:
        new_transform = cmds.createNode('transform', name=_safe_name(name),
                                          parent=parent_transform)
        new_transform = cmds.ls(new_transform, long=True)[0]
        
        # =========================================================
        # 关键修复：使用相对矩阵对齐，防止履带被移动后部件飞脱
        # =========================================================
        if bind_transform and cmds.objExists(bind_transform):
            try:
                # 获取父级（原大网格）的世界矩阵
                m_parent = cmds.xform(parent_transform, q=True, matrix=True, ws=True)
                # 获取绑定的世界矩阵
                m_bind = cmds.xform(bind_transform, q=True, matrix=True, ws=True)
                # 计算相对矩阵（bind 相对于 parent 的局部矩阵）
                rel_m = om2.MMatrix(m_bind) * om2.MMatrix(m_parent).inverse()
                # 应用到新节点的局部矩阵
                cmds.xform(new_transform, matrix=list(rel_m))
            except Exception:
                pass
        # =========================================================

    except Exception as e:
        log(f"MergeGroup slot '{name}' create failed: {e!r}", 'WARNING')
        return

    sel = om2.MSelectionList()
    sel.add(new_transform)
    mobj = sel.getDependNode(0)

    nv = len(positions)
    points = om2.MPointArray()
    points.setLength(nv)
    for i in range(nv):
        p = positions[i]
        points[i] = om2.MPoint(float(p[0]), float(p[1]), float(p[2]))

    counts = om2.MIntArray()
    counts.setLength(len(tris))
    for i in range(len(tris)):
        counts[i] = 3

    connects = om2.MIntArray()
    connects.setLength(len(tris) * 3)
    k = 0
    for t in tris:
        connects[k] = t[0]
        connects[k + 1] = t[1]
        connects[k + 2] = t[2]
        k += 3

    fn_mesh = om2.MFnMesh()
    try:
        fn_mesh.create(points, counts, connects, parent=mobj)
    except Exception as e:
        log(f"MergeGroup slot mesh failed: {e!r}", 'WARNING')
        return
        
    mesh_full_path = fn_mesh.fullPathName()

    # ---- 提取并分配 UV ----
    if getattr(shape, 'uvs', None) and len(shape.uvs) > 0:
        try:
            u_array = om2.MFloatArray()
            v_array = om2.MFloatArray()
            for g_idx in vert_indices:
                if g_idx < len(shape.uvs):
                    u, v = shape.uvs[g_idx]
                else:
                    u, v = 0.0, 0.0
                u_array.append(float(u))
                v_array.append(float(v))

            uv_sets = fn_mesh.getUVSetNames()
            if "map1" in uv_sets:
                uv_name = "map1"
            elif uv_sets:
                uv_name = uv_sets[0]
            else:
                fn_mesh.createUVSet("map1")
                uv_name = "map1"

            fn_mesh.setUVs(u_array, v_array, uv_name)

            face_counts = om2.MIntArray()
            face_counts.setLength(len(tris))
            for i in range(len(tris)):
                face_counts[i] = 3

            face_uv_ids = om2.MIntArray()
            face_uv_ids.setLength(len(tris) * 3)
            k = 0
            for t in tris:
                face_uv_ids[k] = t[0]
                face_uv_ids[k + 1] = t[1]
                face_uv_ids[k + 2] = t[2]
                k += 3

            fn_mesh.assignUVs(face_counts, face_uv_ids, uv_name)
        except Exception as e:
            log(f"MergeGroup slot UV assign failed on '{name}': {e!r}", 'WARNING')

    # ---- 继承原网格材质（带兜底）----
    if not base_sg or not cmds.objExists(base_sg):
        # base_sg 为空时，从父 transform 的子树里找第一个有 SG 的 shape
        # （应对 _process_merge_children 未取 base_sg，或 base_shapes 提前被删的情况）
        base_sg = _find_sg_under(parent_transform)
        if base_sg:
            log(f"Slot {name}: base_sg fallback → {base_sg}", 'DEBUG')
        else:
            log(f"Slot {name}: no base_sg found under {parent_transform}", 'WARNING')

    if base_sg and cmds.objExists(base_sg):
        try:
            cmds.sets(mesh_full_path, edit=True, forceElement=base_sg)
            log(f"Slot {name}: assigned {base_sg}", 'DEBUG')
        except Exception as e:
            log(f"MergeGroup slot assign material failed: {e!r}", 'WARNING')


def _process_merge_children(import_id, shape_map, shape_id_to_obj, log):
    """MergeChildren: 按 generic_data 分槽(g = child_index/32767)。"""
    for sid, shape in shape_map.items():
        if shape.generic_data is None or shape.has_skin:
            continue
        if getattr(shape, 'entity_type_int', 1) != 1:
            continue  # 树形 shape 不拆

        root_name = shape_id_to_obj.get(sid)
        if not root_name or not cmds.objExists(root_name):
            continue

        # 分槽
        g_to_verts = {}
        for v_idx, g in enumerate(shape.generic_data):
            slot = int(round(g * 32767.0))
            g_to_verts.setdefault(slot, []).append(v_idx)
        if len(g_to_verts) <= 1:
            continue

        root_transform = _get_transform_of(root_name)

        # 获取原大网格的材质（继承给拆分后的子网格）
        base_sg = None
        base_shapes = cmds.listRelatives(root_transform, shapes=True,
                                          fullPath=True) or []
        if base_shapes:
            base_sgs = cmds.listConnections(base_shapes[0],
                                             type='shadingEngine') or []
            if not base_sgs:
                try:
                    sets = cmds.listSets(object=base_shapes[0], type=1) or []
                    base_sgs = [s for s in sets
                                if cmds.nodeType(s) == 'shadingEngine']
                except Exception:
                    base_sgs = []
            if base_sgs:
                base_sg = base_sgs[0]
            log(f"MergeChildren {root_name.split('|')[-1]}: "
                f"base_sg={base_sg}, shapes={len(base_shapes)}", 'DEBUG')
        else:
            log(f"MergeChildren {root_name.split('|')[-1]}: no shapes to inherit",
                'DEBUG')

        for slot_idx, (g_val, verts) in enumerate(sorted(g_to_verts.items())):
            _build_slot_mesh(
                shape, verts, root_transform, root_transform,
                slot_idx, import_id, log, base_sg=base_sg,
            )


def _process_skin_weights(import_id, shape_map, shape_id_to_obj, log):
    """Skin: skinCluster + 批量 setWeights。

    Maya 的 skinCluster 要求 bind target 必须是 **joint** 类型,且不能是 mesh 自身
    的 transform。本插件里 i3d skin 的 bind target 通常被当作普通 transform,
    因此这里做类型筛选:
      - 有 shape 子节点 → 是 mesh transform,排除
      - nodeType != 'joint' → 排除(不做隐式转换,避免改变用户场景)
    全部被过滤时,整支 skin 跳过(保留静态位置),并打 INFO。
    """
    for sid, shape in shape_map.items():
        if not shape.is_armature_skin:
            continue
        obj_name = shape_id_to_obj.get(sid)
        if not obj_name or not cmds.objExists(obj_name):
            continue

        # 统一取完整路径,消除短名歧义
        longs = cmds.ls(obj_name, long=True)
        if longs:
            obj_name = longs[0]

        # 找 bind transforms
        raw = ""
        try:
            if cmds.attributeQuery('i3d_skinBindNodeIds_raw',
                                    node=obj_name, exists=True):
                raw = cmds.getAttr(f"{obj_name}.i3d_skinBindNodeIds_raw")
        except Exception:
            pass
        if not raw:
            continue
        try:
            bind_ids = [int(x) for x in str(raw).split() if x.strip()]
        except ValueError:
            continue
        if not bind_ids:
            continue

        # 建 node_id -> transform(完整路径) 映射
        nid_to_obj = {}
        for o in cmds.ls(type='transform', long=True):
            try:
                if cmds.attributeQuery('i3d_nodeId', node=o, exists=True):
                    nid = cmds.getAttr(f"{o}.i3d_nodeId")
                    nid_to_obj[int(nid)] = o
            except Exception:
                pass

        # 过滤:只保留 joint 类型;排除 mesh transform
        joint_binds = []
        for nid in bind_ids:
            b = nid_to_obj.get(nid)
            if not b or not cmds.objExists(b):
                continue
            if cmds.listRelatives(b, shapes=True):
                continue  # mesh transform
            if cmds.nodeType(b) != 'joint':
                continue
            joint_binds.append(b)

        if not joint_binds:
            log(f"Skin skipped on '{obj_name}': no joint-type bind targets "
                f"({len(bind_ids)} raw bind id(s))", 'INFO')
            continue

        # skinCluster
        cluster = None
        try:
            cmds.select([obj_name] + joint_binds, replace=True)
            result = cmds.skinCluster(
                obj_name, *joint_binds,
                toSelectedBones=True, bindMethod=0,
                normalizeWeights=1, maximumInfluences=4,
            )
            for r in result:
                if cmds.nodeType(r) == 'skinCluster':
                    cluster = r
                    break
        except Exception as e:
            log(f"skinCluster failed on '{obj_name}': {e!r}", 'WARNING')
            continue

        if cluster is None:
            continue

        # 权重(MFnSkinCluster 批量)
        try:
            sel = om2.MSelectionList()
            sel.add(cluster)
            cluster_mobj = sel.getDependNode(0)
            fn_skin = om2.MFnSkinCluster(cluster_mobj)

            sel2 = om2.MSelectionList()
            sel2.add(obj_name)
            dag = sel2.getDagPath(0)
            if dag.node().apiType() == om2.MFn.kTransform:
                shapes = cmds.listRelatives(obj_name, shapes=True, fullPath=True)
                if shapes:
                    sel2.clear()
                    sel2.add(shapes[0])
                    dag = sel2.getDagPath(0)

            influence_paths = fn_skin.influenceObjects()
            inf_index = {p.fullPathName().split('|')[-1]: i
                         for i, p in enumerate(influence_paths)}

            n_verts = len(shape.positions)
            n_inf = len(influence_paths)

            if n_verts * n_inf > 2_000_000:
                log(f"Skipped setWeights on '{obj_name}': "
                    f"{n_verts} verts x {n_inf} joints too large", 'WARNING')
                continue

            weights_flat = [0.0] * (n_verts * n_inf)
            if shape.blend_weights and shape.blend_indices:
                for v_idx in range(n_verts):
                    bw = shape.blend_weights[v_idx]
                    bi = shape.blend_indices[v_idx]
                    for w, bone_slot in zip(bw, bi):
                        if w == 0.0 or bone_slot >= len(bind_ids):
                            continue
                        bone = nid_to_obj.get(bind_ids[bone_slot])
                        if not bone:
                            continue
                        short_bone = bone.split('|')[-1]
                        inf_i = inf_index.get(short_bone)
                        if inf_i is None:
                            continue
                        weights_flat[v_idx * n_inf + inf_i] = float(w)

            comp = om2.MFnSingleIndexedComponent().create(
                om2.MFn.kMeshVertComponent)
            fn_comp = om2.MFnSingleIndexedComponent(comp)
            fn_comp.addElements(list(range(n_verts)))

            fn_skin.setWeights(
                dag, comp,
                om2.MIntArray(range(n_inf)),
                om2.MDoubleArray(weights_flat),
                True,
            )
        except Exception as e:
            log(f"setWeights failed on '{obj_name}': {e!r}", 'WARNING')

        try:
            cmds.delete(f"{obj_name}.i3d_skinBindNodeIds_raw")
        except Exception:
            pass


# ============================================================
# Section 9c: 场景级重复材质合并（导入末尾自动执行）
# ============================================================

def _merge_duplicate_materials_scene_wide(log, protect_prefixes=("FS25_Collision",)):
    """合并场景内参数完全相同的材质。只在主导入末尾调用一次。

    背景：主 i3d 和 crawler/wheel 子导入各自维护独立的 material_cache，
    同一贴图的不同写法（或不同 materialId 但同贴图）会在两次 import_i3d
    调用中各建一套 SG。本函数在主导入结束时做一次场景级去重。

    保留策略：
      - 挂载物体最多的 SG 为主
      - 有非 surfaceShader 连接（displacement/volume）的 SG 跳过不删
      - customParameter_* 从被合并 shader 复制到主 shader
      - FS25_Collision 系列永不参与
    返回 (合并数, 删除 SG 数)。
    """
    import os

    def _fp(shader, attr):
        if not cmds.attributeQuery(attr, node=shader, exists=True):
            return "N/A"
        inputs = cmds.listConnections(f"{shader}.{attr}",
                                       source=True, destination=False) or []
        if inputs:
            node = inputs[0]
            if cmds.nodeType(node) == 'bump2d':
                up = cmds.listConnections(f"{node}.bumpValue",
                                           source=True, destination=False) or []
                if up:
                    node = up[0]
            if cmds.nodeType(node) == 'file':
                return f"FILE:{os.path.basename(cmds.getAttr(f'{node}.fileTextureName'))}"
            return f"NODE:{cmds.nodeType(node)}"
        try:
            val = cmds.getAttr(f"{shader}.{attr}")
            if isinstance(val, list) and isinstance(val[0], tuple):
                return tuple(round(v, 3) for v in val[0])
            return round(val, 3) if isinstance(val, float) else val
        except Exception:
            return "ERROR"

    def _sig(shader):
        if not shader:
            return ""
        parts = [cmds.nodeType(shader)]
        for a in ('color', 'baseColor', 'transparency', 'opacity',
                  'specularColor', 'specularRoughness', 'metalness',
                  'normalCamera', 'emissionColor', 'incandescence'):
            v = _fp(shader, a)
            if v != "N/A":
                parts.append(f"{a}={v}")
        for a in ('customShaderVariation', 'customShaderId'):
            if cmds.attributeQuery(a, node=shader, exists=True):
                parts.append(f"{a}={cmds.getAttr(f'{shader}.{a}')}")
        return "|".join(str(p) for p in parts)

    def _shapes(members):
        out = []
        for m in members or []:
            if '.' in m:
                out.append(m)
                continue
            if not cmds.objExists(m):
                continue
            if cmds.nodeType(m) == 'transform':
                out.extend(cmds.listRelatives(m, shapes=True, fullPath=True) or [])
            else:
                out.append(m)
        return out

    def _copy_params(src, dst):
        if not (cmds.objExists(src) and cmds.objExists(dst)):
            return
        for a in cmds.listAttr(src, userDefined=True) or []:
            if not a.startswith('customParameter_'):
                continue
            if cmds.attributeQuery(a, node=dst, exists=True):
                continue
            try:
                v = cmds.getAttr(f"{src}.{a}")
                cmds.addAttr(dst, longName=a, dataType='string')
                cmds.setAttr(f"{dst}.{a}", v, type='string')
            except Exception:
                pass

    sgs = cmds.ls(type='shadingEngine') or []
    ignore = {'initialShadingGroup', 'initialParticleSE',
              'defaultLightSet', 'defaultTextureList1'}
    sgs = [sg for sg in sgs if sg not in ignore
           and not any(sg.startswith(p) for p in protect_prefixes)]

    groups = {}
    for sg in sgs:
        shaders = cmds.listConnections(f"{sg}.surfaceShader",
                                        source=True, destination=False) or []
        if not shaders:
            continue
        sh = shaders[0]
        sig = _sig(sh)
        if not sig:
            continue
        members = _shapes(cmds.sets(sg, query=True) or [])
        groups.setdefault(sig, []).append({'sg': sg, 'shader': sh, 'members': members})

    plan = [(s, items) for s, items in groups.items() if len(items) > 1]
    if not plan:
        return 0, 0

    merged = deleted = 0
    cmds.undoInfo(openChunk=True)
    try:
        for sig, items in plan:
            items.sort(key=lambda x: (-len(x['members']), len(x['shader'])))
            master = items[0]
            for dup in items[1:]:
                extra = [c for c in (cmds.listConnections(
                            dup['sg'], source=True, destination=False,
                            type='shader') or []) if c != dup['shader']]
                if extra:
                    log(f"Material merge skipped {dup['sg']}: "
                        f"still connected to {extra}", 'DEBUG')
                    continue
                if dup['members']:
                    try:
                        cmds.sets(dup['members'], edit=True,
                                  forceElement=master['sg'])
                    except Exception as e:
                        log(f"Material redirect failed {dup['sg']}: {e!r}",
                            'WARNING')
                        continue
                _copy_params(dup['shader'], master['shader'])
                try:
                    cmds.delete(dup['sg'])
                    deleted += 1
                except Exception as e:
                    log(f"Material SG delete failed {dup['sg']}: {e!r}",
                        'WARNING')
                    continue
                try:
                    if not cmds.listConnections(dup['shader'], type='shadingEngine'):
                        cmds.delete(dup['shader'])
                except Exception:
                    pass
                merged += 1
    finally:
        cmds.undoInfo(closeChunk=True)

    if merged:
        log(f"Material merge: {merged} duplicate(s) merged, "
            f"{deleted} SG deleted", 'INFO')
    return merged, deleted


# ============================================================
# Section 9b: Wheel / Crawler loading hooks (placeholder)
# ============================================================

def _import_wheels_for_vehicle(vehicle_xml_path, fs25_data_base, import_id,
                               i3d_dir, log):
    """加载车辆轮子(阶段 1: tire + rim_outer + rim_inner + weight + hub)。"""
    try:
        from i3d import i3d_wheel_loader
    except ImportError:
        log("Wheel loading: i3d_wheel_loader module not found", 'WARNING')
        return

    data_dir = fs25_data_base if fs25_data_base else ""
    if not data_dir or not os.path.isdir(data_dir):
        log("Wheel loading skipped: fs25_data_base not configured "
            "($data/ paths cannot be resolved)", 'WARNING')
        return

    try:
        n = i3d_wheel_loader.load_all_wheels(
            vehicle_xml_path=vehicle_xml_path,
            data_dir=data_dir,
            import_id=import_id,
            config_index=0,   # 阶段 1:默认第一个 config
            brand_index=0,    # 阶段 1:默认第一个 brand
            dim_col=0,        # 阶段 1:默认第一个 size column
            report=log,
            fs25_data_base=fs25_data_base,
            importer_func=import_i3d,
        )
        log(f"Wheels loaded: {n} part(s)", 'INFO')
    except Exception as e:
        log(f"Wheel loading failed: {e!r}", 'WARNING')
        traceback.print_exc()


def _import_crawlers_for_vehicle(vehicle_xml_path, fs25_data_base, import_id,
                                 i3d_dir, log):
    """加载履带(Raupenfahrwerke)。"""
    try:
        from i3d import i3d_crawler_loader
    except ImportError:
        log("Crawler loading: i3d_crawler_loader module not found", 'WARNING')
        return

    data_dir = fs25_data_base if fs25_data_base else ""
    if not data_dir or not os.path.isdir(data_dir):
        log("Crawler loading skipped: fs25_data_base not configured "
            "($data/ paths cannot be resolved)", 'WARNING')
        return

    try:
        n = i3d_crawler_loader.load_crawlers(
            vehicle_xml_path=vehicle_xml_path,
            data_dir=data_dir,
            import_id=import_id,
            config_index=0,
            report=log,
            wrap=True,
            importer_func=import_i3d,
        )
        if n > 0:
            log(f"Crawlers loaded: {n} part(s)", 'INFO')
        else:
            log("Crawlers: no crawler configuration found in config 0", 'INFO')
    except Exception as e:
        log(f"Crawler loading failed: {e!r}", 'WARNING')
        traceback.print_exc()


# ============================================================
# Section 10: Main entry
# ============================================================

def import_i3d(i3d_filepath, fs25_data_base,
               auto_hide_invisible_shapes=True,
               terrain_lod='HALF',
               terrain_base_color=_DEFAULT_TERRAIN_BASE_COLOR,
               frame_view=True,
               import_lights=False,
               import_cameras=False,
               import_wheels=True,
               import_crawlers=True,
               config_xml_path=None,
               is_sub_import=False,
               log=None):
    """
    导入一个 .i3d 文件。返回 (导入对象数, 警告数)。

    参数:
        i3d_filepath         - .i3d 文件路径
        fs25_data_base       - FS25 游戏根目录(含 data/);可留空
        auto_hide_invisible_shapes - 隐藏 visibility=false 的 shape
        terrain_lod          - 'OFF' | 'QUARTER' | 'HALF' | 'FULL'
        terrain_base_color   - 地形颜色 (r, g, b) 线性
        frame_view           - 导入后是否 frame 视图
        import_lights        - 是否导入 Light 节点(默认 False)
        import_cameras       - 是否导入 Camera 节点(默认 False)
        import_wheels        - 是否加载车辆轮子(默认 True;
                               需同时提供 config_xml_path 才能真正生效)
        import_crawlers      - 是否加载履带(默认 True;同上)
        config_xml_path      - 车辆 config XML(如 vario1000.xml)。
                               wheel / crawler 加载必须有它;不填则跳过。
        log                  - 可选日志函数
    """
    global _current_import_options
    _current_import_options = {
        'import_lights': bool(import_lights),
        'import_cameras': bool(import_cameras),
        'import_wheels': bool(import_wheels),
        'import_crawlers': bool(import_crawlers),
    }
    # 局部快照：wheel 加载用 importer_func=import_i3d 触发子导入，
    # 子导入会重设模块级 _current_import_options。本函数体后续（尤其
    # 7b 段的 wheel / crawler 分支）必须读这份快照，不能读全局。
    _opts_local = dict(_current_import_options)

    log = _make_logger(log)

    # 只有主导入重置计数器；子导入不清零，让缺失数统一累加到主导入
    if not is_sub_import:
        _TEXTURE_MISSING['count'] = 0

    # 关掉 MEL 命令回显（会刷屏 plugNodeStripped / evalDeferred 等 Maya 内部日志）
    _old_echo = None
    try:
        _old_echo = cmds.scriptEditorInfo(q=True, echoAllCommands=True)
        cmds.scriptEditorInfo(echoAllCommands=False)
    except Exception:
        _old_echo = None

    fs25_data_base = fs25_data_base or ""
    if fs25_data_base and not os.path.isdir(fs25_data_base):
        raise ValueError(f"fs25_data_base not found: {fs25_data_base}")

    filepath = Path(i3d_filepath)
    if not filepath.is_file():
        raise FileNotFoundError(f"i3d file not found: {filepath}")

    i3d_dir = filepath.parent
    import_id = f"{filepath.stem}_{uuid.uuid4().hex[:8]}"

    # --- 1. 解析 XML ---
    log(f"Parsing XML: {filepath.name}")
    try:
        scene = i3d_xml_parser.parse_i3d(filepath)
    except Exception as e:
        log(f"XML parse failed: {e}", 'ERROR')
        raise

    log(f"  {len(scene.roots)} root node(s), "
        f"{len(scene.materials)} material(s), "
        f"{len(scene.files)} file(s)")

    # --- 2. 地形识别 ---
    terrain_roots = [r for r in scene.roots if r.kind == 'TerrainTransformGroup']
    if terrain_roots:
        log(f"Map detected — importing terrain only")
        roots_to_process = terrain_roots
    else:
        roots_to_process = scene.roots

    # --- 3. Shapes 解码 ---
    shape_map = {}
    spline_map = {}
    counts = {'shapes': 0, 'splines': 0, 'empties': 0,
              'lights': 0, 'cameras': 0, 'hidden': 0, 'warnings': 0}

    has_shapes = any(_has_any_shape_nodes(r) for r in roots_to_process)
    if has_shapes:
        shapes_file = i3d_dir / (filepath.name + '.shapes')
        if not shapes_file.exists():
            raise FileNotFoundError(f"Missing shapes binary: {shapes_file}")
        log(f"Decoding shapes binary: {shapes_file.name}")
        try:
            container = i3d_shapes_reader.read_shapes_file(str(shapes_file))
        except Exception as e:
            log(f"Shapes decode failed: {e}", 'ERROR')
            raise

        for entity in container.entities:
            etype = entity.entity_type.name
            try:
                if etype == 'SHAPE':
                    s = i3d_shapes_models.parse_shape_entity(
                        entity, container.header.version)
                    shape_map[s.id] = s
                elif etype in ('SPLINE', 'SPLINE_L'):
                    sp = i3d_shapes_models.parse_spline_entity(
                        entity, container.header.version)
                    spline_map[sp.id] = sp
            except Exception as e:
                log(f"Entity decode failed ({etype}): {e}", 'WARNING')
                counts['warnings'] += 1

        log(f"  {len(shape_map)} shape(s) + {len(spline_map)} spline(s)")

    # --- 4. 创建 import group（子导入不创建,直接用场景根） ---
    if is_sub_import:
        # 子导入(wheel tire/rim/crawler)不创建 import group,
        # 顶层对象会 parent 到 parent=None,由调用者负责
        group = None
    else:
        try:
            group = cmds.createNode('transform', name=_safe_name(import_id))
            cmds.setAttr(f"{group}.useOutlinerColor", True)
            cmds.setAttr(f"{group}.outlinerColor", 0.3, 0.5, 0.8)
        except Exception as e:
            log(f"Import group creation failed: {e}", 'ERROR')
            raise

    # --- 5. 缓存 ---
    mesh_cache = {}
    material_cache = {}
    image_cache = {}
    shape_id_to_obj = {}
    objects_to_hide = []

    # --- 6. 遍历 ---
    log(f"Building scene tree...")
    for ri, root in enumerate(roots_to_process):
        node_path = f"{ri}>"
        try:
            _build_node(
                root, parent=group if group else None,
                scene=scene, node_path=node_path,
                import_id=import_id,
                mesh_cache=mesh_cache, material_cache=material_cache,
                image_cache=image_cache,
                shape_map=shape_map, spline_map=spline_map,
                shape_id_to_obj=shape_id_to_obj,
                i3d_dir=i3d_dir, fs25_data_base=fs25_data_base,
                terrain_lod=terrain_lod,
                terrain_base_color=terrain_base_color,
                counts=counts, objects_to_hide=objects_to_hide, log=log,
            )
        except Exception as e:
            log(f"Root {ri} build failed: {e}", 'WARNING')
            counts['warnings'] += 1
            traceback.print_exc()

    # --- 7. 后处理 ---
    if shape_map:
        log("Post-processing: MergeGroups / MergeChildren / Skin")
        try:
            _process_merge_groups(import_id, shape_map, shape_id_to_obj, log)
        except Exception as e:
            log(f"MergeGroup pass failed: {e}", 'WARNING')
            counts['warnings'] += 1

        try:
            _process_merge_children(import_id, shape_map, shape_id_to_obj, log)
        except Exception as e:
            log(f"MergeChildren pass failed: {e}", 'WARNING')
            counts['warnings'] += 1

        try:
            _process_skin_weights(import_id, shape_map, shape_id_to_obj, log)
        except Exception as e:
            log(f"Skin pass failed: {e}", 'WARNING')
            counts['warnings'] += 1

    # --- 7b. Wheel / Crawler（子导入跳过，防递归） ---
    if is_sub_import:
        _vehicle_xml = None
    else:
        _vehicle_xml = config_xml_path if config_xml_path else None
        if _vehicle_xml and not os.path.isfile(_vehicle_xml):
            log(f"config_xml_path not found: {_vehicle_xml}", 'WARNING')
            _vehicle_xml = None

        #log(f"[DIAG] before wheel: "
        #    f"import_wheels={_current_import_options['import_wheels']}, "
        #    f"import_crawlers={_current_import_options['import_crawlers']}",
        #   'INFO')

        if _opts_local['import_wheels']:
            if _vehicle_xml:
                try:
                    _import_wheels_for_vehicle(
                        _vehicle_xml, fs25_data_base, import_id, filepath.parent, log,
                    )
                except Exception as e:
                    log(f"Wheel loading failed: {e!r}", 'WARNING')
                    counts['warnings'] += 1
            else:
                log("Wheels enabled but no vehicle config XML provided — "
                    "skipped (pass config_xml_path=<vehicle>.xml to load tires/rims).",
                    'INFO')

        #log(f"[DIAG] before crawler: "
        #    f"import_wheels={_current_import_options['import_wheels']}, "
        #    f"import_crawlers={_current_import_options['import_crawlers']}",
        #   'INFO')

        if _opts_local['import_crawlers']:
            if _vehicle_xml:
                try:
                    _import_crawlers_for_vehicle(
                        _vehicle_xml, fs25_data_base, import_id, filepath.parent, log,
                    )
                except Exception as e:
                    log(f"Crawler loading failed: {e!r}", 'WARNING')
                    counts['warnings'] += 1
            else:
                log("Crawlers enabled but no vehicle config XML provided — skipped.",
                    'INFO')


    # --- 8. 隐藏 ---
    if auto_hide_invisible_shapes and objects_to_hide:
        for obj in objects_to_hide:
            if cmds.objExists(obj):
                try:
                    cmds.setAttr(f"{obj}.visibility", 0)
                    counts['hidden'] += 1
                except Exception:
                    pass

    # --- 9. 视图（子导入跳过） ---
    if not is_sub_import and frame_view and group and cmds.objExists(group):
        try:
            cmds.select(group, replace=True)
            cmds.viewFit(group, all=True)
        except Exception:
            pass

    # --- 10. 清理 ---
    try:
        cmds.select(clear=True)
    except Exception:
        pass

    # --- 10b. 主导入末尾：合并跨子导入产生的重复材质 ---
    if not is_sub_import and import_wheels is not None:
        try:
            _merge_duplicate_materials_scene_wide(log)
        except Exception as e:
            log(f"Material merge pass failed: {e!r}", 'WARNING')
            counts['warnings'] += 1


    # --- 11. 汇总 ---
    # 只有主导入把累计的纹理缺失数并入 warnings 并清零；
    # 子导入不清零、不汇总，由主导入统一汇报。
    if not is_sub_import:
        texture_missing = _TEXTURE_MISSING['count']
        counts['warnings'] += texture_missing
        _TEXTURE_MISSING['count'] = 0
    else:
        texture_missing = 0

    total = counts['shapes'] + counts['splines'] + counts['empties'] \
            + counts['lights'] + counts['cameras']
    log(f"Import done: {total} object(s) "
        f"[shapes: {counts['shapes']}, splines: {counts['splines']}, "
        f"empties: {counts['empties']}, lights: {counts['lights']}, "
        f"cameras: {counts['cameras']}], "
        f"hidden: {counts['hidden']}, "
        f"warnings: {counts['warnings']}"
        + (f" (texture missing: {texture_missing})" if texture_missing else ""))

    # 恢复 echoAllCommands
    if _old_echo is not None:
        try:
            cmds.scriptEditorInfo(echoAllCommands=_old_echo)
        except Exception:
            pass

    return total, counts['warnings']


# ============================================================
# Section 11: UI dialog
# ============================================================

def _get_pyside():
    try:
        from PySide6 import QtWidgets, QtCore  # Maya 2024+
        return QtWidgets, QtCore, "PySide6"
    except ImportError:
        from PySide2 import QtWidgets, QtCore  # Maya 2022-2023
        return QtWidgets, QtCore, "PySide2"

_dialog_instance = None


def show_import_dialog():
    """显示导入对话框(非模态,不阻塞 Maya 主界面)。"""
    global _dialog_instance
    QtWidgets, QtCore, _ = _get_pyside()

    def _get_opt(key, default=''):
        try:
            return cmds.optionVar(query=key) if cmds.optionVar(exists=key) else default
        except Exception:
            return default

    def _set_opt(key, value):
        try:
            if isinstance(value, str):
                cmds.optionVar(stringValue=(key, value))
            else:
                cmds.optionVar(intValue=(key, int(value)))
        except Exception:
            pass

    class Dialog(QtWidgets.QDialog):
        def __init__(self, parent=None):
            super(Dialog, self).__init__(parent or _get_maya_main_window())
            self.setWindowTitle("Import FS25 i3d")
            self.setMinimumWidth(1000)
            self.setWindowFlags(self.windowFlags() | QtCore.Qt.Window)
            self._build_ui()

        def _auto_find_config_xml(self, *_args):
            """根据当前 i3d 路径自动查找并填入同名车辆 config XML。

            触发：i3d 输入框 textChanged（browse / 手动输入 / 拖放 / 初始化）。
            行为：
              - i3d 未就绪：不动 xml，状态清空
              - 找到同名 xml：填入 + 状态 "✓ 同名 XML"
              - 未找到：当前 xml 有效则保留 + 状态 "⚠ 无同名 XML"，
                        否则清空 xml
            """
            i3d_path = self.file_edit.text().strip().strip('"').strip("'")

            if (not i3d_path
                    or not i3d_path.lower().endswith('.i3d')
                    or not os.path.isfile(i3d_path)):
                self._update_xml_status(None)
                return

            found = _find_sibling_xml(i3d_path)
            if found:
                cur = self.xml_edit.text().strip().strip('"').strip("'")
                if cur != found:
                    self.xml_edit.setText(found)
                _set_opt('fs25_i3d_config_xml', found)
                self._update_xml_status(found, source="auto")
            else:
                cur = self.xml_edit.text().strip().strip('"').strip("'")
                if cur and os.path.isfile(cur):
                    self._update_xml_status(cur, source="missing")
                else:
                    if self.xml_edit.text():
                        self.xml_edit.clear()
                    _set_opt('fs25_i3d_config_xml', '')
                    self._update_xml_status(None)

        def _update_xml_status(self, xml_path, source="auto"):
            """更新 xml 字段旁的状态提示。source: auto / manual / missing。"""
            if not hasattr(self, 'xml_status'):
                return
            if xml_path and source == "auto":
                self.xml_status.setText("✓ 同名 XML")
                self.xml_status.setStyleSheet(
                    "color: #2a7; font-size: 11px; padding-left: 6px;")
            elif xml_path and source == "manual":
                self.xml_status.setText("✓ 已指定")
                self.xml_status.setStyleSheet(
                    "color: #37a; font-size: 11px; padding-left: 6px;")
            elif xml_path and source == "missing":
                self.xml_status.setText("⚠ 无同名 XML")
                self.xml_status.setStyleSheet(
                    "color: #c85; font-size: 11px; padding-left: 6px;")
            else:
                self.xml_status.setText("")

        def _on_xml_manually_edited(self, text):
            """用户手动编辑 xml 字段（textEdited 只在交互时触发，setText 不触发）。"""
            t = text.strip().strip('"').strip("'")
            if t and os.path.isfile(t):
                self._update_xml_status(t, source="manual")
            else:
                self._update_xml_status(None)

        def _build_ui(self):
            layout = QtWidgets.QVBoxLayout(self)

            # --- i3d file ---
            row = QtWidgets.QHBoxLayout()
            row.addWidget(QtWidgets.QLabel("i3d file:"))
            self.file_edit = QtWidgets.QLineEdit(_get_opt('fs25_i3d_last_file'))
            row.addWidget(self.file_edit, 1)
            browse = QtWidgets.QPushButton("...")
            browse.clicked.connect(self._browse_file)
            row.addWidget(browse)
            layout.addLayout(row)

            # 实时响应：browse 选完 / 手动输入 / 拖放 / 初始化 都会触发
            self.file_edit.textChanged.connect(self._auto_find_config_xml)

            # --- FS25 data base ---
            row = QtWidgets.QHBoxLayout()
            row.addWidget(QtWidgets.QLabel("FS25 data base (optional):"))
            self.data_edit = QtWidgets.QLineEdit(_get_opt('fs25_i3d_data_base'))
            self.data_edit.setPlaceholderText(
                "游戏根目录。留空 = 不解析游戏贴图 (纯Mod车辆可不填)")
            row.addWidget(self.data_edit, 1)
            browse = QtWidgets.QPushButton("...")
            browse.clicked.connect(self._browse_data)
            row.addWidget(browse)
            layout.addLayout(row)

            # --- Vehicle config XML (optional) ---
            row = QtWidgets.QHBoxLayout()
            row.addWidget(QtWidgets.QLabel("Vehicle config XML (optional):"))
            self.xml_edit = QtWidgets.QLineEdit(_get_opt('fs25_i3d_config_xml'))
            self.xml_edit.setPlaceholderText(
                "车辆 config XML (如 vario1000.xml)。Wheel/Crawler 加载必须有它")
            row.addWidget(self.xml_edit, 1)
            # 同名 XML 匹配状态提示（✓ 同名 XML / ✓ 已指定 / ⚠ 无同名 XML）
            self.xml_status = QtWidgets.QLabel("")
            self.xml_status.setMinimumWidth(110)
            self.xml_status.setStyleSheet(
                "color: #888; font-size: 11px; padding-left: 6px;")
            row.addWidget(self.xml_status)
            browse = QtWidgets.QPushButton("...")
            browse.clicked.connect(self._browse_xml)
            row.addWidget(browse)
            layout.addLayout(row)
            # 用户手动编辑 xml 时刷新状态（setText 不触发 textEdited）
            self.xml_edit.textEdited.connect(self._on_xml_manually_edited)

            layout.addSpacing(8)

            # --- Import options ---
            self.hide_invisible = QtWidgets.QCheckBox(
                "Auto-hide invisible shapes (visibility=false)")
            self.hide_invisible.setChecked(
                bool(_get_opt('fs25_i3d_hide_invisible', 0)))
            layout.addWidget(self.hide_invisible)

            self.frame_view = QtWidgets.QCheckBox("Frame view after import")
            self.frame_view.setChecked(bool(_get_opt('fs25_i3d_frame_view', 1)))
            layout.addWidget(self.frame_view)

            self.import_lights = QtWidgets.QCheckBox(
                "Import lights (default: off)")
            self.import_lights.setChecked(
                bool(_get_opt('fs25_i3d_import_lights', 0)))
            layout.addWidget(self.import_lights)

            self.import_cameras = QtWidgets.QCheckBox(
                "Import cameras (default: off)")
            self.import_cameras.setChecked(
                bool(_get_opt('fs25_i3d_import_cameras', 0)))
            layout.addWidget(self.import_cameras)

            self.import_wheels = QtWidgets.QCheckBox(
                "Import wheels (default: on; needs config XML)")
            self.import_wheels.setChecked(
                bool(_get_opt('fs25_i3d_import_wheels', 1)))
            layout.addWidget(self.import_wheels)

            self.import_crawlers = QtWidgets.QCheckBox(
                "Import crawlers (default: on; needs config XML)")
            self.import_crawlers.setChecked(
                bool(_get_opt('fs25_i3d_import_crawlers', 1)))
            layout.addWidget(self.import_crawlers)

            row = QtWidgets.QHBoxLayout()
            row.addWidget(QtWidgets.QLabel("Terrain LOD:"))
            self.lod_combo = QtWidgets.QComboBox()
            self.lod_combo.addItems(['OFF', 'QUARTER', 'HALF', 'FULL'])
            saved = _get_opt('fs25_i3d_terrain_lod')
            if saved and saved in ('OFF', 'QUARTER', 'HALF', 'FULL'):
                self.lod_combo.setCurrentText(saved)
            else:
                self.lod_combo.setCurrentText('HALF')
            row.addWidget(self.lod_combo, 1)
            layout.addLayout(row)

            layout.addSpacing(8)

            btn_row = QtWidgets.QHBoxLayout()
            btn_row.addStretch()
            cancel = QtWidgets.QPushButton("Cancel")
            cancel.clicked.connect(self.reject)
            btn_row.addWidget(cancel)
            ok = QtWidgets.QPushButton("Import")
            ok.setDefault(True)
            ok.clicked.connect(self._do_import)
            btn_row.addWidget(ok)
            layout.addLayout(btn_row)

            # 对话框打开时，如果 i3d 已预填路径，立即探测同名 XML
            # （延迟到事件循环，等所有控件构造完成）
            QtCore.QTimer.singleShot(0, self._auto_find_config_xml)

        def _browse_file(self):
            path, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, "Select .i3d file", self.file_edit.text(),
                "i3d files (*.i3d)")
            if path:
                self.file_edit.setText(path)

        def _browse_data(self):
            path = QtWidgets.QFileDialog.getExistingDirectory(
                self, "Select FS25 data base", self.data_edit.text())
            if path:
                self.data_edit.setText(path)
                # setText 会触发 textChanged → 自动同步同名 XML

        def _browse_xml(self):
            path, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, "Select vehicle config XML", self.xml_edit.text(),
                "XML files (*.xml)")
            if path:
                self.xml_edit.setText(path)
                # 用户手动选择，刷新状态为 "✓ 已指定"
                self._on_xml_manually_edited(path)

        def _do_import(self):
            i3d_path = self.file_edit.text().strip()
            data_base = self.data_edit.text().strip()
            config_xml = self.xml_edit.text().strip()

            if not i3d_path or not os.path.isfile(i3d_path):
                cmds.warning("Please select a valid .i3d file.")
                return
            if data_base and not os.path.isdir(data_base):
                cmds.warning("FS25 data base folder does not exist.")
                return
            if config_xml and not os.path.isfile(config_xml):
                cmds.warning("Vehicle config XML does not exist.")
                return

            _set_opt('fs25_i3d_last_file', i3d_path)
            _set_opt('fs25_i3d_data_base', data_base)
            _set_opt('fs25_i3d_config_xml', config_xml)
            _set_opt('fs25_i3d_hide_invisible', self.hide_invisible.isChecked())
            _set_opt('fs25_i3d_frame_view', self.frame_view.isChecked())
            _set_opt('fs25_i3d_import_lights', self.import_lights.isChecked())
            _set_opt('fs25_i3d_import_cameras', self.import_cameras.isChecked())
            _set_opt('fs25_i3d_import_wheels', self.import_wheels.isChecked())
            _set_opt('fs25_i3d_import_crawlers', self.import_crawlers.isChecked())
            _set_opt('fs25_i3d_terrain_lod', self.lod_combo.currentText())

            hide = self.hide_invisible.isChecked()
            lod = self.lod_combo.currentText()
            frame = self.frame_view.isChecked()
            lights = self.import_lights.isChecked()
            cameras = self.import_cameras.isChecked()
            wheels = self.import_wheels.isChecked()
            crawlers = self.import_crawlers.isChecked()

            self.accept()

            def _run():
                cmds.progressWindow(title="FS25 i3d Import",
                                    progress=0, status="Importing...",
                                    isInterruptable=True)
                try:
                    import_i3d(
                        i3d_path, data_base,
                        auto_hide_invisible_shapes=hide,
                        terrain_lod=lod,
                        frame_view=frame,
                        import_lights=lights,
                        import_cameras=cameras,
                        import_wheels=wheels,
                        import_crawlers=crawlers,
                        config_xml_path=config_xml or None,
                    )
                except Exception as e:
                    cmds.error(f"Import failed: {e!r}")
                    traceback.print_exc()
                finally:
                    cmds.progressWindow(endProgress=True)


            import maya.utils
            maya.utils.executeDeferred(_run)

    # 非模态:show() 不阻塞,用户可继续操作 Maya
    try:
        if _dialog_instance is not None:
            _dialog_instance.close()
            _dialog_instance.deleteLater()
    except Exception:
        pass
    _dialog_instance = Dialog()
    _dialog_instance.show()
    _dialog_instance.raise_()
    _dialog_instance.activateWindow()

# ============================================================
# Section 11b: 履带独立调试工具
# ============================================================

def _find_node_by_path(parent, path_str):
    """在 XML 树中寻找节点，具有包裹层穿透能力"""
    if not path_str or path_str == "":
        return parent
    curr = parent
    for idx_str in path_str.split('|'):
        try:
            idx = int(idx_str)
            dag_tags = {'TransformGroup', 'Shape', 'ReferenceNode', 'Camera', 'Light', 'TerrainTransformGroup'}
            children = [child for child in curr if child.tag in dag_tags]
            
            # 穿透包裹层（i3D, Scene 等）
            while len(children) == 0 and len(curr) > 0:
                curr = curr[0]
                children = [child for child in curr if child.tag in dag_tags]
                
            if idx < 0 or idx >= len(children):
                return None
            curr = children[idx]
        except ValueError:
            return None
    return curr

# ============================================================
# Section 11b: 履带独立调试工具
# ============================================================

def show_crawler_debug_dialog():
    """显示履带独立调试窗口（包含 3D 生成和 2D 几何参考）"""
    QtWidgets, QtCore, _ = _get_pyside()

    class CrawlerDebugDialog(QtWidgets.QDialog):
        def __init__(self, parent=None):
            super(CrawlerDebugDialog, self).__init__(parent or _get_maya_main_window())
            self.setWindowTitle("FS25 履带独立调试工具")
            self.setMinimumWidth(650)
            self.setWindowFlags(self.windowFlags() | QtCore.Qt.WindowStaysOnTopHint)
            self._build_ui()

        def _build_ui(self):
            layout = QtWidgets.QVBoxLayout(self)
            
            # 1. XML 路径
            row1 = QtWidgets.QHBoxLayout()
            row1.addWidget(QtWidgets.QLabel("履带 XML:"))
            self.xml_edit = QtWidgets.QLineEdit()
            self.xml_edit.textChanged.connect(self._update_i3d_path)
            row1.addWidget(self.xml_edit)
            btn_xml = QtWidgets.QPushButton("...")
            btn_xml.clicked.connect(self._browse_xml)
            row1.addWidget(btn_xml)
            layout.addLayout(row1)
            
            # 2. 游戏目录
            row2 = QtWidgets.QHBoxLayout()
            row2.addWidget(QtWidgets.QLabel("FS25 游戏目录:"))
            self.data_edit = QtWidgets.QLineEdit()
            self.data_edit.textChanged.connect(self._update_i3d_path)
            row2.addWidget(self.data_edit)
            btn_data = QtWidgets.QPushButton("...")
            btn_data.clicked.connect(self._browse_data)
            row2.addWidget(btn_data)
            layout.addLayout(row2)
            
            # 3. 自动解析的 I3D 路径（只读）
            row3 = QtWidgets.QHBoxLayout()
            row3.addWidget(QtWidgets.QLabel("解析到 I3D:"))
            self.i3d_edit = QtWidgets.QLineEdit()
            self.i3d_edit.setReadOnly(True)
            row3.addWidget(self.i3d_edit)
            layout.addLayout(row3)
            
            # 4. 履带宽度
            row4 = QtWidgets.QHBoxLayout()
            row4.addWidget(QtWidgets.QLabel("履带宽度 (Track Width):"))
            self.tw_spin = QtWidgets.QDoubleSpinBox()
            self.tw_spin.setValue(1.0)
            row4.addWidget(self.tw_spin)
            row4.addStretch()
            layout.addLayout(row4)
            
            layout.addSpacing(10)
            
            btn_layout = QtWidgets.QHBoxLayout()
            btn_import = QtWidgets.QPushButton("导入并生成 3D 包络")
            btn_import.setMinimumHeight(36)
            btn_import.setStyleSheet("background-color: #2a7; color: white; font-weight: bold;")
            btn_import.clicked.connect(self._do_import)
            btn_layout.addWidget(btn_import)
            
            btn_2d = QtWidgets.QPushButton("生成 2D 参考图形")
            btn_2d.setMinimumHeight(36)
            btn_2d.setStyleSheet("background-color: #37a; color: white;")
            btn_2d.clicked.connect(self._do_draw_2d)
            btn_layout.addWidget(btn_2d)
            
            layout.addLayout(btn_layout)
            
            try:
                if cmds.optionVar(exists="fs25_crawler_dbg_xml"):
                    self.xml_edit.setText(cmds.optionVar(q="fs25_crawler_dbg_xml"))
                if cmds.optionVar(exists="fs25_crawler_dbg_data"):
                    self.data_edit.setText(cmds.optionVar(q="fs25_crawler_dbg_data"))
            except Exception:
                pass

        def _browse_xml(self):
            path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "选择履带 XML", self.xml_edit.text(), "XML Files (*.xml)")
            if path: self.xml_edit.setText(path)

        def _browse_data(self):
            path = QtWidgets.QFileDialog.getExistingDirectory(self, "选择游戏根目录", self.data_edit.text())
            if path: self.data_edit.setText(path)

        def _update_i3d_path(self, *args):
            xml_path = self.xml_edit.text().strip()
            data_dir = self.data_edit.text().strip()
            
            if not xml_path or not os.path.isfile(xml_path):
                self.i3d_edit.setText("")
                return
                
            xml_dir = os.path.dirname(xml_path)
            xml_stem = os.path.splitext(os.path.basename(xml_path))[0]
            found_i3d = None
            
            for ext in ('.i3d', '.I3D'):
                cand = os.path.join(xml_dir, xml_stem + ext)
                if os.path.isfile(cand):
                    found_i3d = cand
                    break
                    
            if not found_i3d:
                import xml.etree.ElementTree as ET
                try:
                    root = ET.parse(xml_path).getroot()
                    f = root.find("file")
                    if f is not None and f.get("name"):
                        name = f.get("name")
                        if data_dir and os.path.isdir(data_dir):
                            from i3d import i3d_wheel_resolver
                            resolved = i3d_wheel_resolver._abs_data(data_dir, name)
                            if resolved and os.path.isfile(resolved):
                                found_i3d = resolved
                        if not found_i3d:
                            rel_cand = os.path.normpath(os.path.join(xml_dir, name))
                            if os.path.isfile(rel_cand):
                                found_i3d = rel_cand
                except Exception:
                    pass
                    
            if found_i3d and os.path.isfile(found_i3d):
                self.i3d_edit.setText(found_i3d)
                self.i3d_edit.setStyleSheet("background-color: #e6ffe6; color: #333;")
            else:
                self.i3d_edit.setText("未找到对应的 I3D 文件")
                self.i3d_edit.setStyleSheet("background-color: #ffe6e6; color: #333;")

        def _do_draw_2d(self):
            """生成 2D 轮廓参考图形（含真实包络线）"""
            from i3d import i3d_wheel_resolver, i3d_crawler_loader, i3d_wheel_loader, i3d_crawler_path
            
            xml_path = self.xml_edit.text().strip()
            data_dir = self.data_edit.text().strip()
            i3d_path = self.i3d_edit.text().strip()
            
            if not os.path.isfile(xml_path) or not os.path.isfile(i3d_path):
                cmds.warning("请检查 XML 和 I3D 路径是否有效！")
                return
                
            res = i3d_wheel_resolver._read_crawler_xml(data_dir, xml_path)
            if len(res) == 4:
                _, left_p, right_p, rotating = res
                extra = []
            else:
                _, left_p, right_p, rotating, extra = res

            if not rotating:
                cmds.warning("XML 中未找到 rotatingParts。")
                return

            self.setEnabled(False)
            try:
                left_nodes = cmds.ls("Crawler_Debug_Left", long=True)
                if left_nodes:
                    # 方案 A：抓取场景中的 3D 履带节点
                    left_root = left_nodes[0]
                    left_el = None
                    for o in i3d_crawler_loader._descendants(left_root):
                        if i3d_wheel_loader._get_str_attr(o, 'i3d_node_path') == left_p:
                            left_el = o
                            break
                    if not left_el:
                        left_el = left_root
                        
                    if cmds.objExists("belt_debug_grp"):
                        cmds.delete("belt_debug_grp")
                    grp = cmds.group(em=True, name="belt_debug_grp")
                    # 关键修复：使用 relative=True，避免 Maya 自动抵消世界位置
                    cmds.parent(grp, left_el, relative=True)
                    
                    by_path = {i3d_wheel_loader._get_str_attr(o, 'i3d_node_path'): o for o in i3d_crawler_loader._descendants(left_root)}
                    wheels_data = []
                    for node, xml_radius in rotating + extra:
                        key = i3d_crawler_loader._join_path(left_p, node)
                        o = by_path.get(key)
                        if o:
                            p = cmds.xform(o, q=True, translation=True, worldSpace=False)
                            wheels_data.append((p[2], p[1], xml_radius))
                else:
                    # 方案 B：极速文本解析（带上所有父级平移和旋转）
                    import xml.etree.ElementTree as ET
                    croot = ET.parse(xml_path).getroot()
                    file_el = croot.find("file")
                    left_node_str = file_el.get("leftNode", "0")
                    
                    i3d_root = ET.parse(i3d_path).getroot()
                    scene = i3d_root.find("Scene")
                    root_node = scene if scene is not None else i3d_root
                    
                    total_tx, total_ty, total_tz = 0.0, 0.0, 0.0
                    total_rx, total_ry, total_rz = 0.0, 0.0, 0.0
                    
                    curr = root_node
                    dag_tags = {'TransformGroup', 'Shape', 'ReferenceNode', 'Camera', 'Light', 'TerrainTransformGroup'}
                    for idx_str in left_node_str.split('|'):
                        children = [child for child in curr if child.tag in dag_tags]
                        if len(children) == 0 and len(curr) > 0:
                            curr = curr[0]
                            children = [child for child in curr if child.tag in dag_tags]
                        curr = children[int(idx_str)]
                        
                        t = curr.get("translation")
                        if t:
                            p = [float(x) for x in t.split()]
                            total_tx += p[0]
                            total_ty += p[1]
                            total_tz += p[2]
                        r = curr.get("rotation")
                        if r:
                            p = [float(x) for x in r.split()]
                            total_rx += p[0]
                            total_ry += p[1]
                            total_rz += p[2]
                            
                    left_el = curr
                    
                    if cmds.objExists("belt_debug_grp"):
                        cmds.delete("belt_debug_grp")
                    grp = cmds.group(em=True, name="belt_debug_grp")
                    
                    try:
                        cmds.setAttr(f"{grp}.translateX", total_tx)
                        cmds.setAttr(f"{grp}.translateY", total_ty)
                        cmds.setAttr(f"{grp}.translateZ", total_tz)
                        cmds.setAttr(f"{grp}.rotateX", total_rx)
                        cmds.setAttr(f"{grp}.rotateY", total_ry)
                        cmds.setAttr(f"{grp}.rotateZ", total_rz)
                    except Exception:
                        pass
                    
                    wheels_data = []
                    for r in croot.find("rotatingParts").findall("rotatingPart"):
                        node_str = r.get("node")
                        radius = float(r.get("radius", 0))
                        
                        curr = left_el
                        ty, tz = 0.0, 0.0
                        for idx_str in node_str.split('|'):
                            children = [child for child in curr if child.tag in dag_tags]
                            curr = children[int(idx_str)]
                            t = curr.get("translation")
                            if t:
                                parts = [float(x) for x in t.split()]
                                ty += parts[1]
                                tz += parts[2]
                        wheels_data.append((tz, ty, radius))

                # 绘图
                positions = []
                for i, (z, y, r) in enumerate(wheels_data):
                    loc = cmds.spaceLocator(name=f"wheelCenter_{i}")[0]
                    cmds.xform(loc, translation=(0, y, z))
                    # 关键修复：加上 relative=True
                    cmds.parent(loc, grp, relative=True)
                    
                    circle = cmds.circle(radius=r, normal=(1,0,0), name=f"wheelCircle_{i}")[0]
                    cmds.xform(circle, translation=(0, y, z))
                    # 关键修复：加上 relative=True
                    cmds.parent(circle, grp, relative=True)
                    
                    positions.append((0, y, z))
                
                # === 核心新增：调用真实算法生成包络线 ===
                if wheels_data:
                    # build_belt_path 要求的格式是 (y, z, radius)
                    belt_inputs = [(y, z, r) for z, y, r in wheels_data]
                    try:
                        belt_pts, cum, length = i3d_crawler_path.build_belt_path(belt_inputs)
                        if belt_pts and len(belt_pts) > 0:
                            curve_positions = []
                            # 兼容可能返回的坐标格式
                            first_pt = belt_pts[0]
                            if hasattr(first_pt, 'x'):  # MPoint
                                curve_positions = [(0, p.y, p.z) for p in belt_pts]
                            else:  # tuple (y, z)
                                curve_positions = [(0, p[0], p[1]) for p in belt_pts]
                                
                            curve_positions.append(curve_positions[0]) # 首尾闭合
                            
                            curve = cmds.curve(p=curve_positions, degree=1, name="belt_envelope_debug")
                            cmds.parent(curve, grp, relative=True)
                            
                            # 设为亮红色，方便与轮子区分
                            shape = cmds.listRelatives(curve, shapes=True)[0]
                            cmds.setAttr(f"{shape}.overrideEnabled", 1)
                            cmds.setAttr(f"{shape}.overrideColor", 13) 
                    except Exception as e:
                        print(f"[Debug] 生成包络线失败: {e}")
                # ===================================
                    
                cmds.select(grp, replace=True)
                cmds.viewFit(grp, all=True)
                print(f"[Debug] 2D 参考图生成完毕（提取 {len(wheels_data)} 个轮子，已绘制红色包络线）。")
                
            except Exception as e:
                cmds.warning(f"生成 2D 失败: {e}")
                import traceback
                traceback.print_exc()
            finally:
                self.setEnabled(True)

        def _do_import(self):
            """导入并生成 3D 包络"""
            from i3d import i3d_crawler_loader, i3d_wheel_resolver, i3d_reference_loader, i3d_wheel_loader

            xml_path = self.xml_edit.text().strip()
            data_dir = self.data_edit.text().strip()
            i3d_path = self.i3d_edit.text().strip()
            tw = self.tw_spin.value()
            
            if not os.path.isfile(xml_path) or not os.path.isfile(i3d_path):
                cmds.warning("请检查 XML 和 I3D 路径是否有效！")
                return
                
            cmds.optionVar(sv=("fs25_crawler_dbg_xml", xml_path))
            cmds.optionVar(sv=("fs25_crawler_dbg_data", data_dir))

            try:
                res = i3d_wheel_resolver._read_crawler_xml(data_dir, xml_path)
                if len(res) == 4:
                    _, left_p, right_p, rotating = res
                    extra = []
                else:
                    _, left_p, right_p, rotating, extra = res
                    
                roots = i3d_reference_loader.import_referenced_i3d(
                    i3d_path, parent=None, report=print, fs25_data_base=data_dir, importer_func=import_i3d
                )
                if not roots: return
                
                # 精确匹配左右侧的模板根节点
                root_key_l = left_p[:left_p.index(">")+1] if ">" in left_p else left_p
                root_key_r = right_p[:right_p.index(">")+1] if ">" in right_p else right_p
                
                tmpl_l = None
                tmpl_r = None
                for r in roots:
                    p = i3d_wheel_loader._get_str_attr(r, 'i3d_node_path')
                    if p == root_key_l: tmpl_l = r
                    if p == root_key_r: tmpl_r = r
                    
                if not tmpl_l: tmpl_l = roots[0]
                if not tmpl_r: tmpl_r = roots[-1] if len(roots) > 1 else roots[0]
                
                left = cmds.duplicate(tmpl_l, name="Crawler_Debug_Left")[0]
                hide_r = i3d_crawler_loader._hide_root_for_path([left], right_p)
                if hide_r: i3d_crawler_loader._hide_subtree(hide_r)
                spec_l = {"show_path": left_p, "rotating": rotating, "extra_rotating": extra, "track_width": tw}
                i3d_crawler_loader._wrap_crawler(left, spec_l, report=print)
                
                right = cmds.duplicate(tmpl_r, name="Crawler_Debug_Right")[0]
                hide_l = i3d_crawler_loader._hide_root_for_path([right], left_p)
                if hide_l: i3d_crawler_loader._hide_subtree(hide_l)
                spec_r = {"show_path": right_p, "rotating": rotating, "extra_rotating": extra, "track_width": tw}
                i3d_crawler_loader._wrap_crawler(right, spec_r, report=print)
                
                cmds.delete(tmpl_l)
                if tmpl_r and tmpl_r != tmpl_l:
                    cmds.delete(tmpl_r)
                    
                if cmds.objExists("Crawler_Debug_Group"): cmds.delete("Crawler_Debug_Group")
                grp = cmds.group(em=True, name="Crawler_Debug_Group")
                cmds.parent(left, right, grp)
                cmds.select(grp, replace=True)
                cmds.viewFit(grp, all=True)
                print("[Debug] 履带 3D 生成完毕。")
            except Exception as e:
                cmds.warning(f"生成失败: {e}")
                import traceback
                traceback.print_exc()

    try:
        if cmds.window("crawler_debug_win", exists=True):
            cmds.deleteUI("crawler_debug_win")
    except Exception:
        pass
    dlg = CrawlerDebugDialog()
    dlg.show()

# ============================================================
# Section 11c: 单独导入轮胎工具
# ============================================================

def show_wheel_import_dialog():
    """显示单独轮胎导入窗口（直接导入 Tire/Rim 模型到原点）"""
    QtWidgets, QtCore, _ = _get_pyside()

    class WheelImportDialog(QtWidgets.QDialog):
        def __init__(self, parent=None):
            super(WheelImportDialog, self).__init__(parent or _get_maya_main_window())
            self.setWindowTitle("FS25 单独导入轮胎")
            self.setMinimumWidth(500)
            self.setWindowFlags(self.windowFlags() | QtCore.Qt.WindowStaysOnTopHint)
            self._build_ui()

        def _build_ui(self):
            layout = QtWidgets.QVBoxLayout(self)
            
            row1 = QtWidgets.QHBoxLayout()
            row1.addWidget(QtWidgets.QLabel("Tire I3D:"))
            self.tire_edit = QtWidgets.QLineEdit()
            row1.addWidget(self.tire_edit)
            btn_tire = QtWidgets.QPushButton("...")
            btn_tire.clicked.connect(lambda: self._browse(self.tire_edit))
            row1.addWidget(btn_tire)
            layout.addLayout(row1)

            row2 = QtWidgets.QHBoxLayout()
            row2.addWidget(QtWidgets.QLabel("Rim I3D:"))
            self.rim_edit = QtWidgets.QLineEdit()
            row2.addWidget(self.rim_edit)
            btn_rim = QtWidgets.QPushButton("...")
            btn_rim.clicked.connect(lambda: self._browse(self.rim_edit))
            row2.addWidget(btn_rim)
            layout.addLayout(row2)
            
            row3 = QtWidgets.QHBoxLayout()
            row3.addWidget(QtWidgets.QLabel("FS25 数据目录:"))
            self.data_edit = QtWidgets.QLineEdit()
            row3.addWidget(self.data_edit)
            btn_data = QtWidgets.QPushButton("...")
            btn_data.clicked.connect(self._browse_data)
            row3.addWidget(btn_data)
            layout.addLayout(row3)

            layout.addSpacing(10)
            btn_import = QtWidgets.QPushButton("导入到场景原点")
            btn_import.setMinimumHeight(36)
            btn_import.clicked.connect(self._do_import)
            layout.addWidget(btn_import)

        def _browse(self, line_edit):
            path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "选择 I3D 文件", "", "i3d Files (*.i3d)")
            if path: line_edit.setText(path)

        def _browse_data(self):
            path = QtWidgets.QFileDialog.getExistingDirectory(self, "选择游戏根目录", self.data_edit.text())
            if path: self.data_edit.setText(path)

        def _do_import(self):
            tire = self.tire_edit.text().strip()
            rim = self.rim_edit.text().strip()
            data_dir = self.data_edit.text().strip()
            
            from i3d import i3d_reference_loader
            
            grp = cmds.group(em=True, name="Imported_Wheel_Debug")
            
            for path, name in ((tire, "Tire"), (rim, "Rim")):
                if path and os.path.isfile(path):
                    try:
                        roots = i3d_reference_loader.import_referenced_i3d(
                            path, parent=None, report=print, fs25_data_base=data_dir, importer_func=import_i3d
                        )
                        if roots:
                            cmds.parent(roots, grp)
                    except Exception as e:
                        cmds.warning(f"导入 {name} 失败: {e}")
            
            cmds.select(grp, replace=True)
            cmds.viewFit(grp, all=True)

    try:
        if cmds.window("wheel_import_win", exists=True):
            cmds.deleteUI("wheel_import_win")
    except Exception:
        pass
    dlg = WheelImportDialog()
    dlg.show()


def _get_maya_main_window():
    """返回 Maya 主窗口(优先 QMainWindow,PySide2/PySide6 通用)。"""
    try:
        from maya import OpenMayaUI
        ptr = OpenMayaUI.MQtUtil.mainWindow()
        if not ptr:
            return None
        QtWidgets, _, _ = _get_pyside()
        # PySide2 或 PySide6 的 wrapInstance
        try:
            from shiboken6 import wrapInstance
        except ImportError:
            from shiboken2 import wrapInstance
        return wrapInstance(int(ptr), QtWidgets.QMainWindow)
    except Exception:
        return None


# ============================================================
# Section 12: Maya plugin entry
# ============================================================

_MENU_NAME = "fs25_i3d_menu"


def maya_useNewAPI():
    pass


def _install_menu():
    if cmds.menu(_MENU_NAME, exists=True):
        cmds.deleteUI(_MENU_NAME)
    cmds.menu(_MENU_NAME, parent='MayaWindow', label='FS25 i3d',
              tearOff=True)
    
    # 原有的整车导入
    cmds.menuItem(parent=_MENU_NAME, label='Import Full i3d...',
                  command=lambda _: show_import_dialog())
    
    # 分隔线
    cmds.menuItem(parent=_MENU_NAME, divider=True)
    
    # 新增的调试工具
    cmds.menuItem(parent=_MENU_NAME, label='履带独立调试...',
                  command=lambda _: show_crawler_debug_dialog())
    cmds.menuItem(parent=_MENU_NAME, label='单独导入轮胎...',
                  command=lambda _: show_wheel_import_dialog())


def _remove_menu():
    if cmds.menu(_MENU_NAME, exists=True):
        cmds.deleteUI(_MENU_NAME)


def _fs25_import_cmd(*args, **kwargs):
    """MEL 命令包装。MEL 调用: fs25ImportI3D("path", "data_base")"""
    if not args and 'i3d_filepath' not in kwargs:
        raise RuntimeError(
            "fs25ImportI3D 需要 i3d 路径。"
            "用法: fs25ImportI3D(\"X:/mod/vehicle.i3d\", \"C:/FS25\")"
        )
    return import_i3d(*args, **kwargs)


def fs25_import(*args, **kwargs):
    """Python 侧直接调用入口（推荐）。

    示例:
        import i3d_importer
        i3d_importer.fs25_import("X:/mod/vehicle.i3d", "C:/FS25",
                                 config_xml_path="X:/mod/vehicle.xml")
    或在 Maya Script Editor:
        import maya.mel as mel
        mel.eval('fs25ImportI3D("X:/mod/vehicle.i3d", "C:/FS25")')
    """
    return _fs25_import_cmd(*args, **kwargs)

def initializePlugin(plugin):
    vendor = "FS25 i3d Importer"
    version = "0.1.0"
    fn_plugin = om2.MFnPlugin(plugin, vendor, version)
    _install_menu()
    try:
        fn_plugin.registerCommand("fs25ImportI3D", _fs25_import_cmd)
    except Exception as e:
        cmds.warning(
            f"[FS25 i3d] registerCommand('fs25ImportI3D') failed: {e!r}. "
            f"请改用 i3d_importer.fs25_import(...) 或 "
            f"maya.mel.eval('fs25ImportI3D(...)')。"
        )


def uninitializePlugin(plugin):
    _remove_menu()
    try:
        fn_plugin = om2.MFnPlugin(plugin)
        fn_plugin.deregisterCommand("fs25ImportI3D")
    except Exception:
        pass


if globals().get("__name__") == "__main__":
    print("i3d_importer.py: call import_i3d(path, fs25_data_base) to import.")