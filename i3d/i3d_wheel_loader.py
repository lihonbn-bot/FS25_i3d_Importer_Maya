"""
i3d_wheel_loader.py — FS25 wheel 静态导入(Maya 版 / 阶段 1)

阶段 1 范围:
  - tire / outer rim / inner rim / additional weight / hub 的静态导入
  - rimOffset 精确(X 轴,主胎+外轮圈外移,内轮圈只应用自己的 inner_rim_offset)
  - 单胎 & 双胎的 basic placement(additionalWheel 副胎也放置;
    twin connector 笼子暂不生成 → 阶段 2)
  - 简单 (width, diam, diam) 缩放(不做 RIM shader 碟形烘焙 → 阶段 2)

不在阶段 1 范围:
  - twin connector 笼子
  - RIM / RIM_DUAL / HUB_DUAL shader 烘焙
  - crawler 履带绕带

模板管理:
  - 每个 i3d(如 rim001.i3d)只 import 一次
  - 后续所有 driveNode 复用时用 cmds.duplicate(instanceLeaf=True)
    (独立 transform + 共享 mesh)
  - template 原件保留在隐藏 group __fs25_wheel_templates__ 下
"""

import math
import re
import xml.etree.ElementTree as ET

import maya.api.OpenMaya as om2
import maya.cmds as cmds

from . import i3d_wheel_resolver, i3d_reference_loader

INCH = 0.0254

_TEMPLATE_GROUP = "__fs25_wheel_templates__"

# 识别远 LOD / mud 名字:`xxx_lod1`、`xxx_lod2`、`xxx_mudMesh`
_FAR_LOD_RE = re.compile(r'[_:]lod([1-9]\d*)$', re.IGNORECASE)


# ============================================================
# Maya 通用属性 / 层级工具
# ============================================================

def _get_str_attr(node, attr, default=None):
    try:
        if cmds.attributeQuery(attr, node=node, exists=True):
            v = cmds.getAttr(f"{node}.{attr}")
            return v if v is not None else default
    except Exception:
        pass
    return default


def _set_str_attr(node, attr, value):
    try:
        if not cmds.attributeQuery(attr, node=node, exists=True):
            cmds.addAttr(node, longName=attr, dataType='string')
        cmds.setAttr(f"{node}.{attr}", str(value), type='string')
    except Exception:
        pass


def _children(node):
    if not cmds.objExists(node):
        return []
    try:
        return cmds.listRelatives(node, children=True, type='transform',
                                  fullPath=True) or []
    except (ValueError, RuntimeError):
        return []


def _all_descendants(root):
    out = []
    stack = [root]
    while stack:
        node = stack.pop()
        out.append(node)
        stack.extend(_children(node))
    return out


def _long_name(node):
    try:
        names = cmds.ls(node, long=True)
        return names[0] if names else node
    except Exception:
        return node

def _find_mesh_shapes(node):
    """返回 *node* 下所有非中间 mesh shape 的完整路径。"""
    if not cmds.objExists(node):
        return []
    try:
        return cmds.listRelatives(node, allDescendents=True, type='mesh',
                                  noIntermediate=True, fullPath=True) or []
    except (ValueError, RuntimeError):
        return []

def _read_vertex_colors(shape):
    """读 mesh shape 的 CORNER 顶点色。

    返回 (vcol_list, num_verts)。vcol_list[i] 是 (r,g,b,a) 或 None；
    vcol_list 为 None 表示无 colorSet（GPU 默认 (0,0,0,1)，不代表不能 bake）。
    """
    try:
        fn = om2.MFnMesh(shape)
    except Exception:
        return None, 0
    num = fn.numVertices
    try:
        cs_list = cmds.polyColorSet(shape, query=True, allColorSets=True) or []
    except Exception:
        cs_list = []
    if not cs_list:
        return None, num

    try:
        colors, indices = fn.getColors(cs_list[0])
        poly_verts = fn.getVertices()
    except Exception:
        return None, num

    vcol = [None] * num
    for i, vi in enumerate(poly_verts):
        if i < len(indices) and vcol[vi] is None:
            c = colors[indices[i]]
            vcol[vi] = (c.r, c.g, c.b, c.a)
    return vcol, num

# ============================================================
# scale 解析
# ============================================================

def _wd_scale(width_diam):
    """"23 38" -> (0.5842, 0.9652) 绝对 Maya scale,或 None。"""
    if not width_diam:
        return None
    try:
        p = width_diam.split()
        return (float(p[0]) * INCH, float(p[1]) * INCH)
    except (ValueError, IndexError):
        return None


def _parse_scale(scale_str):
    """"0.6 1 1" -> (0.6, 1.0, 1.0),或 None。"""
    if not scale_str:
        return None
    try:
        v = [float(x) for x in scale_str.split()]
    except ValueError:
        return None
    while len(v) < 3:
        v.append(1.0)
    return (v[0], v[1], v[2])

def _wd_pair(wd_str):
    """"16 38" -> (16.0, 38.0) 英寸，或 None。"""
    if not wd_str:
        return None
    try:
        p = wd_str.split()
        return (float(p[0]), float(p[1]))
    except (ValueError, IndexError):
        return None


# ============================================================
# driveNode 映射
# ============================================================

def _drive_object_map(vehicle_xml_path, import_id):
    """i3dMapping id -> vehicle transform 完整路径(通过 i3d_node_path 匹配)。"""
    try:
        root = ET.parse(vehicle_xml_path).getroot()
    except (ET.ParseError, OSError):
        return {}
    id2path = {m.get("id"): m.get("node") for m in root.iter("i3dMapping")
               if m.get("id") and m.get("node")}
    path2obj = {}
    for o in cmds.ls(type='transform', long=True) or []:
        if _get_str_attr(o, 'i3d_import_id') != import_id:
            continue
        p = _get_str_attr(o, 'i3d_node_path')
        if p:
            path2obj[p] = o
    return {mid: path2obj[p] for mid, p in id2path.items() if p in path2obj}

# 位置词排序：无位置词默认前轴
_WHEEL_POS_RANK = {"front": 0, "middle": 1, "mid": 1, "back": 2, "rear": 2}

# 明显不属于 wheel 挂点的 id 关键词，用于过滤 i3dMapping
_NON_WHEEL_KEYWORDS = (
    "camera", "light", "beam", "hydraulic", "steering",
    "pto", "exhaust", "license", "plate", "shadow", "player",
    "pedal", "hand", "foot", "reference", "trailer", "hitch",
    "joint", "decal", "logo", "flap", "pipe", "skin", "seat",
    "wiper", "mirror", "display", "needle", "screen", "terminal",
    "beacon", "turnlight", "worklight", "backlight", "frontlight",
)


def _auto_assign_drive_nodes(specs, drives, vehicle_xml_path, report=None):
    """为没有 drive_node 的 spec 从 i3dMapping 自动匹配 wheel drive 节点。

    FS22/25 惯例：<wheel> 不写 driveNode，靠 isLeft + config 顺序 + i3dMapping
    id 命名规律对位。常见命名：
      - wheelFrontLeft / wheelFrontRight（长名）
      - left / right / leftBack / rightBack（短名）
      - wheelFrontLeft / wheelMiddleLeft / wheelBackLeft（多轴）

    匹配策略：
      1) 从 i3dMapping 筛出所有"wheel 候选"id（含 left/right 且非无关关键词）
      2) 按 isLeft 分左右两组
      3) 组内按位置排序：front < middle < back < 无位置词(默认front)
      4) 按 spec 在自身侧的序号依次分配

    只填 spec.drive_node is None 的项，已有值不动。
    """
    if not vehicle_xml_path or not specs:
        return

    try:
        root = ET.parse(vehicle_xml_path).getroot()
    except (ET.ParseError, OSError):
        return

    def _is_left_id(low):
        if "left" in low:
            return True
        if "right" in low:
            return False
        return None

    def _pos_of(low):
        for k, v in _WHEEL_POS_RANK.items():
            if k in low:
                return v
        return 0   # 无位置词默认前轴

    candidates = []
    for m in root.iter("i3dMapping"):
        mid = m.get("id")
        if not mid:
            continue
        low = mid.lower()
        if any(kw in low for kw in _NON_WHEEL_KEYWORDS):
            continue
        is_l = _is_left_id(low)
        if is_l is None:
            continue
        # 必须含 wheel 或明确方位词
        if not ("wheel" in low
                or any(k in low for k in ("left", "right", "front", "back"))):
            continue
        if mid not in drives:
            if report:
                report(f"auto-drive: '{mid}' in i3dMapping but not in scene, skipped", "DEBUG")
            continue   # Maya 场景里没有对应对象
        candidates.append({
            "id": mid,
            "is_left": is_l,
            "pos": _pos_of(low),
        })

    left_cands = sorted(
        [c for c in candidates if c["is_left"]],
        key=lambda c: (c["pos"], c["id"]),
    )
    right_cands = sorted(
        [c for c in candidates if not c["is_left"]],
        key=lambda c: (c["pos"], c["id"]),
    )

    left_i = 0
    right_i = 0
    for spec in specs:
        if getattr(spec, "drive_node", None):
            continue   # 已有
        if spec.is_left:
            if left_i < len(left_cands):
                spec.drive_node = left_cands[left_i]["id"]
                left_i += 1
        else:
            if right_i < len(right_cands):
                spec.drive_node = right_cands[right_i]["id"]
                right_i += 1

# ============================================================
# shader 通用查询
# ============================================================

def _wheel_mat_prop(obj_path, prop):
    """读取 obj 材质上的 shader 属性（customShaderVariation /
    customParameter_*）。沿 shape -> shadingEngine -> surfaceShader 上溯。"""
    shapes = _find_mesh_shapes(obj_path) or [obj_path]
    for shape in shapes:
        try:
            engines = cmds.listConnections(shape, type='shadingEngine') or []
        except Exception:
            continue
        for sg in engines:
            try:
                shaders = cmds.listConnections(f"{sg}.surfaceShader") or []
            except Exception:
                continue
            for sh in shaders:
                v = _get_str_attr(sh, prop)
                if v:
                    return v
    return None


def _conn_statics(obj_path):
    """numberOfStatics（hook 数量），读 connector material。默认 4。"""
    v = _wheel_mat_prop(obj_path, "customParameter_numberOfStatics")
    if v:
        try:
            return max(1, int(float(str(v).split()[0])))
        except (ValueError, IndexError):
            pass
    return 4

# ============================================================
# 阶段 2: RIM / RIM_DUAL / HUB_DUAL shader bake
# ============================================================

def _bake_rim_mesh(obj_path, width_in, diam_in, statics=None):
    """精确复刻 RIM vertex shader（getRimPos，variations 'rim' /
    'rim_numberOfStatics'）。

    轴向：R(+0.5) → +w/2，G(-0.5) → -w/2，未 mask 保持 x。
    径向 'rim'：f = (diam_m-1)*0.5*(1-blue)，加 hole 项 pos*b*-1
    （runtime z_param = 0）。
    径向 'rim_numberOfStatics'：bolt 块（w<0.5）沿 numberOfStatics 栅格
    刚性位移。

    幂等：shape 上 _i3d_rim_bake 签名。无顶点色时径向偏移仍生效。
    返回 True 表示成功或已按此签名烘焙；False 表示无法烘焙。
    """
    if not cmds.objExists(obj_path):
        return False
    # === 极其健壮的 Mesh 查找 ===
    shape = None
    # 1. 优先找非中间节点的 polygon mesh
    shapes = cmds.listRelatives(obj_path, allDescendents=True, type='mesh', noIntermediate=True, fullPath=True) or []
    for s in shapes:
        if cmds.getAttr(f"{s}.intermediateObject") == 0:
            shape = s
            break
            
    # 2. 如果没找到，直接找所有的 shapes
    if not shape:
        shapes = cmds.listRelatives(obj_path, shapes=True, fullPath=True) or []
        if shapes:
            shape = shapes[0]
            
    if not shape:
        return False
        
    # 强制关闭中间对象标记
    try:
        if cmds.getAttr(f"{shape}.intermediateObject"):
            cmds.setAttr(f"{shape}.intermediateObject", 0)
    except Exception:
        pass

    # === 强制独立化（破开 Instance） ===
    try:
        # 通过复制独立的网格，绕过所有 Instance 和共享数据的限制
        new_obj = cmds.duplicate(obj_path, instanceLeaf=False, upstreamNodes=False)[0]
        # 找到新节点的 shape
        new_shapes = cmds.listRelatives(new_obj, shapes=True, fullPath=True) or []
        if new_shapes:
            # 删掉旧节点
            cmds.delete(obj_path)
            obj_path = new_obj
            shape = new_shapes[0]
    except Exception as e:
        print(f"[RIM BAKE] Clone for uninstance failed: {e!r}")
        
    sig = "rim|%.5f|%.5f|%s" % (width_in, diam_in, statics)
    if _get_str_attr(shape, '_i3d_rim_bake') == sig:
        return True

    vcol, num = _read_vertex_colors(shape)
    try:
        fn = om2.MFnMesh(shape)
        pts = fn.getPoints(om2.MSpace.kObject)
    except Exception as e:
        print(f"[RIM BAKE] MFnMesh constructor failed on {shape}: {e!r}")
        return False
    
    # 确保不是 Instance（实例化网格），否则 setPoints 会失败
    try:
        if cmds.getAttr(f"{shape}.intermediateObject"):
            pass # 跳过中间对象
        cmds.setAttr(f"{shape}.intermediateObject", 0)
        # 如果这个 shape 是被 instance 的，Maya 会在这里报错或需要解实例化
        # 用 polyUnite 或 cmds.listRelatives 检查，如果无法 setPoints，我们尝试打开该属性
    except Exception:
        pass

    try:
        fn = om2.MFnMesh(shape)
        pts = fn.getPoints(om2.MSpace.kObject)
    except Exception:
        return False

    w_m = width_in * INCH
    d_m = diam_in * INCH
    step = (2.0 * math.pi) / statics if statics else 0.0
    new_pts = om2.MPointArray()
    new_pts.setLength(num)

    for i in range(num):
        if vcol and vcol[i] is not None:
            r, g, b, wa = vcol[i]
        else:
            r, g, b, wa = 0.0, 0.0, 0.0, 1.0
        p = pts[i]
        x, y, z = p.x, p.y, p.z

        if statics and wa < 0.5:
            a = math.atan2(z, y)
            a = math.floor(a / step + 0.5) * step
            ny = y + math.cos(a) * (d_m - 1.0) * 0.5
            nz = z + math.sin(a) * (d_m - 1.0) * 0.5
        else:
            ln = math.hypot(y, z)
            yn, zn = (y / ln, z / ln) if ln > 1e-9 else (0.0, 0.0)
            if statics:
                ny = y + yn * (d_m - 1.0) * 0.5
                nz = z + zn * (d_m - 1.0) * 0.5
            else:
                f = (d_m - 1.0) * 0.5 * (1.0 - b)
                ny = y + yn * f - y * b
                nz = z + zn * f - z * b

        nx = r * (x + w_m * 0.5 - 0.5)
        nx += g * (x - w_m * 0.5 + 0.5)
        nx += (1.0 - (r + g)) * x
        new_pts[i] = om2.MPoint(nx, ny, nz)

    try:
        fn.setPoints(new_pts, om2.MSpace.kObject)
    except Exception as e:
        print(f"[RIM BAKE FAILED] {obj_path} -> {e!r}")
        return False

    _set_str_attr(shape, '_i3d_rim_bake', sig)
    return True


def _bake_connector_mesh(obj_path, px, py, pz, pw, diam_m, statics=4):
    """精确复刻 RIM_DUAL shader。

    轴向：R → +0.5*py，G → +0.5*py+pz，B → +0.5*py+pz+pw，未 mask → side*px
    （顺序累加，side = sign(x)）。
    径向：(diam_m-1)*0.5 平移；bolt 块（w<0.5）沿 numberOfStatics 栅格刚性
    位移。幂等：_i3d_conn_bake 签名。无顶点色直接返回 False（caller 走 fallback）。
    """
    if not cmds.objExists(obj_path):
        return False
    shape_list = _find_mesh_shapes(obj_path)
    if not shape_list:
        return False
    shape = shape_list[0]

    sig = "conn|%.5f|%.5f|%.5f|%.5f|%.5f|%d" % (px, py, pz, pw, diam_m, statics)
    if _get_str_attr(shape, '_i3d_conn_bake') == sig:
        return True

    vcol, num = _read_vertex_colors(shape)
    if vcol is None:
        return False

    try:
        fn = om2.MFnMesh(shape)
        pts = fn.getPoints(om2.MSpace.kObject)
    except Exception:
        return False

    step = (2.0 * math.pi) / statics if statics else 0.0
    new_pts = om2.MPointArray()
    new_pts.setLength(num)

    for i in range(num):
        r, g, b, w = (vcol[i] or (0.0, 0.0, 0.0, 1.0))[:4]
        p = pts[i]
        x, y, z = p.x, p.y, p.z
        side = 1.0 if x >= 0 else -1.0

        if w < 0.5:
            a = math.atan2(z, y)
            a = math.floor(a / step + 0.5) * step
            dy, dz = math.cos(a), math.sin(a)
        else:
            ln = math.hypot(y, z)
            dy, dz = (y / ln, z / ln) if ln > 1e-9 else (0.0, 0.0)

        ny = y + dy * (diam_m - 1.0) * 0.5
        nz = z + dz * (diam_m - 1.0) * 0.5

        nx = (1.0 - r) * (1.0 - g) * (1.0 - b) * (x + side * px)
        nx += r * (x + side * (0.5 * py - 1.0))
        nx += g * (x + side * (0.5 * py + pz - 2.0))
        nx += b * (x + side * (0.5 * py + pz + pw - 3.0))
        nx += (1.0 - (r + g + b)) * x
        new_pts[i] = om2.MPoint(nx, ny, nz)

    try:
        fn.setPoints(new_pts, om2.MSpace.kObject)
    except Exception:
        return False
    _set_str_attr(shape, '_i3d_conn_bake', sig)
    return True


def _bake_hubdual_mesh(obj_path, start_in, end_in, uscale):
    """精确复刻 HUB_DUAL shader（getHubDualPos，usePosAndScale 变体）。

    start clamp（R，模型 |x|≈1）→ startPos；end clamp（G，模型 |x|≈4）→ endPos；
    整体 uniform scale。
    """
    if not cmds.objExists(obj_path):
        return False
    shape_list = _find_mesh_shapes(obj_path)
    if not shape_list:
        return False
    shape = shape_list[0]

    sig = "hubdual|%.5f|%.5f|%.5f" % (start_in, end_in, uscale)
    if _get_str_attr(shape, '_i3d_conn_bake') == sig:
        return True

    vcol, num = _read_vertex_colors(shape)
    if vcol is None:
        return False

    try:
        fn = om2.MFnMesh(shape)
        pts = fn.getPoints(om2.MSpace.kObject)
    except Exception:
        return False

    sx = start_in * INCH
    ex = end_in * INCH
    s = uscale
    new_pts = om2.MPointArray()
    new_pts.setLength(num)

    for i in range(num):
        r, g = (vcol[i] or (0.0, 0.0, 0.0, 1.0))[:2]
        p = pts[i]
        x, y, z = p.x, p.y, p.z
        side = 1.0 if x >= 0 else -1.0
        nx = x + r * side * (-1.0)
        nx *= s
        ny = y * s
        nz = z * s
        nx += g * side * (4.0 * (1.0 - s))
        nx += r * side * sx
        nx += g * side * (ex - 4.0)
        new_pts[i] = om2.MPoint(nx, ny, nz)

    try:
        fn.setPoints(new_pts, om2.MSpace.kObject)
    except Exception:
        return False
    _set_str_attr(shape, '_i3d_conn_bake', sig)
    return True
    
def _bake_rim_part(obj_path, p):
    """尝试精确 bake；无 rim shader variation 时退回 (w,d,d) scale 近似。

    bake 成功后 scale 设为 raw_scale 或 1，记录 _i3d_rim_wd 供导出用。
    返回 True 表示已 bake；False 表示走 scale 近似。
    """
    wd = _wd_pair(p.get("bake_wd"))
    if not wd:
        return False
    variation = _wheel_mat_prop(obj_path, "customShaderVariation")
    if variation not in ("rim", "rim_numberOfStatics"):
        w, d = wd
        try:
            cmds.setAttr(f"{obj_path}.scaleX", w * INCH)
            cmds.setAttr(f"{obj_path}.scaleY", d * INCH)
            cmds.setAttr(f"{obj_path}.scaleZ", d * INCH)
        except Exception:
            return False
        _set_str_attr(obj_path, '_i3d_rim_keep_scale', '1')
        return False

    statics = None
    if variation == "rim_numberOfStatics":
        v = _wheel_mat_prop(obj_path, "customParameter_numberOfStatics")
        try:
            statics = max(1, int(float(str(v).split()[0]))) if v else 4
        except (ValueError, IndexError):
            statics = 4

    if not _bake_rim_mesh(obj_path, wd[0], wd[1], statics):
        return False
    raw = p.get("raw_scale")
    s = raw if raw else (1.0, 1.0, 1.0)
    try:
        cmds.setAttr(f"{obj_path}.scaleX", float(s[0]))
        cmds.setAttr(f"{obj_path}.scaleY", float(s[1]))
        cmds.setAttr(f"{obj_path}.scaleZ", float(s[2]))
    except Exception:
        pass
    _set_str_attr(obj_path, '_i3d_rim_wd', p["bake_wd"])
    _set_str_attr(obj_path, '_i3d_rim_keep_scale', '1' if raw else '')
    return True

# ============================================================
# 阶段 2: connector 放置
# ============================================================

def _place_connector(conn_path, p):
    """按参考实现放置连接器：
    - 挂到 MAIN wheel 中心（translate 全 0；#offset 在此 code path 忽略）
    - 应用 XML scale
    - simple / posscale 两模式各自走 shader bake；失败走 approx
    """
    if not cmds.objExists(conn_path):
        return
    drive = p["drive"]
    try:
        cur_parent = cmds.listRelatives(conn_path, parent=True, fullPath=True)
        if not cur_parent or cur_parent[0] != drive:
            res = cmds.parent(conn_path, drive)
            if res:
                conn_path = _long_name(res[0])
    except Exception:
        return
    try:
        for a in ("translateX", "translateY", "translateZ",
                  "rotateX", "rotateY", "rotateZ"):
            cmds.setAttr(f"{conn_path}.{a}", 0.0)
        s = p["scale"] if p["scale"] else (1.0, 1.0, 1.0)
        cmds.setAttr(f"{conn_path}.scaleX", float(s[0]))
        cmds.setAttr(f"{conn_path}.scaleY", float(s[1]))
        cmds.setAttr(f"{conn_path}.scaleZ", float(s[2]))
    except Exception:
        pass

    mode = p.get("conn_mode") or ("simple" if p.get("conn_simple", True)
                                  else "widthdiam")
    meshes = _find_mesh_shapes(conn_path)
    ok = False

    if mode == "simple":
        wi = p.get("conn_width_in") or 0.0
        diam_m = (p.get("conn_diam_in") or 0.0) * INCH
        if wi > 0 and diam_m > 0 and meshes:
            py_in = wi + (p.get("conn_spo_in") or 0.0)
            pz_in = (p.get("conn_gap_in") or 0.0) + (p.get("conn_epo_in") or 0.0)
            pw_in = p.get("conn_hook_in") or wi
            ok = True
            for m in meshes:
                ok = _bake_connector_mesh(
                    m, 0.0, py_in * INCH, pz_in * INCH, pw_in * INCH,
                    diam_m, _conn_statics(m)) and ok
            if ok:
                _set_str_attr(conn_path, '_i3d_conn_shader', 'rimDual')
                _set_str_attr(conn_path, '_i3d_conn_connectorPos',
                              "0 %.4f %.4f %.4f" % (py_in, pz_in, pw_in))
                _set_str_attr(conn_path, '_i3d_conn_widthAndDiam',
                              "40 %.4f 1" % (p.get("conn_diam_in") or 40.0))
    elif mode == "posscale":
        st = p.get("conn_start_in")
        en = p.get("conn_end_in")
        us = p.get("conn_uscale")
        if st is not None and en is not None and meshes:
            ok = True
            for m in meshes:
                ok = _bake_hubdual_mesh(m, st, en, us if us else 1.0) and ok
            if ok:
                _set_str_attr(conn_path, '_i3d_conn_shader', 'hubDual')
                _set_str_attr(conn_path, '_i3d_conn_posAndScale',
                              "%.4f %.4f %.4f" % (st, en, us if us else 1.0))

    if not ok:
        _place_connector_approx(conn_path, drive, p.get("diam_scale", 1.0))


def _place_connector_approx(conn_path, drive, diam_scale):
    """Fallback：测量同 drive 下 rim / tire 实际 x 跨度，缩放 + 居中 connector。"""
    rim_xs = []
    tire_xs = []
    for o in cmds.ls(type='transform', long=True) or []:
        if _get_str_attr(o, '_i3d_wheel_of') != drive:
            continue
        role = _get_str_attr(o, '_i3d_wheel_role')
        if role not in ('rim_outer', 'rim_inner', 'tire'):
            continue
        try:
            bb = cmds.exactWorldBoundingBox(o)
        except Exception:
            continue
        if role == 'tire':
            tire_xs.extend([bb[0], bb[3]])
        else:
            rim_xs.extend([bb[0], bb[3]])
    if not rim_xs or not tire_xs:
        return
    rim_width = max(rim_xs) - min(rim_xs)
    tire_center = (min(tire_xs) + max(tire_xs)) / 2.0

    shapes = _find_mesh_shapes(conn_path)
    if not shapes:
        return
    try:
        fn = om2.MFnMesh(shapes[0])
        pts = fn.getPoints(om2.MSpace.kObject)
    except Exception:
        return
    if fn.numVertices == 0:
        return
    xs = [p.x for p in pts]
    raw_x = max(xs) - min(xs)
    raw_cx = (max(xs) + min(xs)) / 2.0
    if raw_x < 1e-6:
        return
    new_sx = rim_width / raw_x

    # tire_center 是世界坐标，转到 drive local（用 drive 世界矩阵的逆）
    try:
        dw = cmds.xform(drive, query=True, matrix=True, worldSpace=True)
        dinv = om2.MMatrix(dw).inverse()
        wp = om2.MPoint(tire_center, 0.0, 0.0, 1.0)
        lp = wp * dinv
        tire_center_local = lp.x
    except Exception:
        tire_center_local = tire_center

    try:
        cmds.setAttr(f"{conn_path}.scaleX", float(new_sx))
        cmds.setAttr(f"{conn_path}.scaleY", float(diam_scale))
        cmds.setAttr(f"{conn_path}.scaleZ", float(diam_scale))
        cmds.setAttr(f"{conn_path}.translateX",
                     float(tire_center_local - raw_cx * new_sx))
    except Exception:
        pass

# ============================================================
# parts 生成(从 WheelSpec / HubSpec -> 可放置 parts)
# ============================================================

def _needed_parts(specs, hubs, drives):
    """把 specs + hubs 展开成可放置的 parts。

    阶段 1 包含: tire / rim_outer / rim_inner / weight / hub
    阶段 1 跳过: connector(spec.connector_i3d 忽略)
    """
    parts = []

    def key(dn, role, i3d, node, bx, suffix=""):
        return "%s|%s|%s|%s|%.3f%s" % (dn, role, i3d or "", node or "", bx,
                                        suffix)

    for s in specs:
        d = drives.get(s.drive_node)
        if d is None:
            continue
        direction = 1.0 if s.is_left else -1.0
        rs = _wd_scale(s.rim_width_diam)
        rs3 = (rs[0], rs[1], rs[1]) if rs else None
        bx = s.base_x

        # --- tire(应用 rimOffset)---
        if s.tire_i3d:
            parts.append(dict(
                key=key(d, "tire", s.tire_i3d, "root", bx),
                role="tire",
                drive=d, i3d=s.tire_i3d,
                src_kind="root", root_index=0, node=None,
                locx=bx + s.rim_offset * direction,
                scale=None, hide_lod=True,
                rotz=(math.pi if s.tire_is_inverted else 0.0),
            ))

        # --- outer rim(应用 rimOffset)---
        if s.outer_rim_i3d and s.outer_rim_node:
            outer_raw_scale = _parse_scale(s.outer_rim_scale)
            wd_suffix = ("|wd=" + s.rim_width_diam) if s.rim_width_diam else ""
            parts.append(dict(
                key=key(d, "rim_outer", s.outer_rim_i3d, s.outer_rim_node, bx,
                        suffix=wd_suffix),
                role="rim_outer",
                drive=d, i3d=s.outer_rim_i3d,
                src_kind="node", root_index=0, node=s.outer_rim_node,
                locx=bx + s.rim_offset * direction,
                scale=(outer_raw_scale if outer_raw_scale else rs3),
                hide_lod=False,
                rim_wd=(None if outer_raw_scale else s.rim_width_diam),
                bake_wd=s.rim_width_diam,
                raw_scale=outer_raw_scale,
                rotz=(math.pi if s.outer_rim_is_inverted else 0.0),
            ))

        # --- inner rim(不应用 rimOffset,只有自己的 inner_rim_offset)---
        inner = s.inner_rim_node_left if s.is_left else s.inner_rim_node_right
        inner_i3d = s.inner_rim_i3d or s.outer_rim_i3d
        if inner_i3d and inner and not s.drop_inner_rim:
            inner_wd_str = s.inner_rim_width_diam or s.rim_width_diam
            irs = _wd_scale(inner_wd_str)
            irs3 = (irs[0], irs[1], irs[1]) if irs else None
            inner_raw_scale = _parse_scale(s.inner_rim_scale)
            wd_suffix = ("|wd=" + inner_wd_str) if inner_wd_str else ""
            parts.append(dict(
                key=key(d, "rim_inner", inner_i3d, inner, bx,
                        suffix=wd_suffix),
                role="rim_inner",
                drive=d, i3d=inner_i3d,
                src_kind="node", root_index=0, node=inner,
                locx=bx + s.inner_rim_offset * direction,
                scale=(inner_raw_scale if inner_raw_scale else irs3),
                hide_lod=False,
                rim_wd=(None if inner_raw_scale else inner_wd_str),
                bake_wd=inner_wd_str,
                raw_scale=inner_raw_scale,
                rotz=(math.pi if s.inner_rim_is_inverted else 0.0),
            ))

        # --- weight(additional)---
        if s.add_i3d:
            anode = s.add_node_left if s.is_left else s.add_node_right
            if anode:
                parts.append(dict(
                    key=key(d, "weight", s.add_i3d, anode, bx),
                    role="weight",
                    drive=d, i3d=s.add_i3d,
                    src_kind="node", root_index=0, node=anode,
                    locx=bx + s.add_offset * direction,
                    scale=_parse_scale(s.add_scale),
                    hide_lod=False,
                ))

        if s.connector_i3d:
            cnode = (s.connector_node_left if s.is_left
                     else s.connector_node_right)
            if cnode:
                try:
                    diam_in = (s.connector_diameter
                               or float(s.rim_width_diam.split()[1]))
                except (AttributeError, ValueError, IndexError):
                    diam_in = 0.0
                parts.append(dict(
                    key=key(d, "connector", s.connector_i3d, cnode, bx),
                    role="connector",
                    drive=d, i3d=s.connector_i3d,
                    src_kind="node", root_index=0, node=cnode,
                    locx=0.0,
                    scale=_parse_scale(s.connector_scale),
                    hide_lod=False,
                    is_connector=True,
                    conn_width_in=(s.phys_width / INCH if s.phys_width else 0.0),
                    conn_gap_in=s.connector_gap / INCH,
                    conn_diam_in=diam_in,
                    conn_hook_in=s.connector_hook_offset,
                    conn_spo_in=s.connector_start_pos_offset,
                    conn_epo_in=s.connector_end_pos_offset,
                    conn_simple=s.connector_simple,
                    conn_mode=s.connector_mode,
                    conn_start_in=s.connector_start_pos,
                    conn_end_in=s.connector_end_pos,
                    conn_uscale=s.connector_uniform_scale,
                    diam_scale=(rs[1] if rs else 1.0),
                ))

    # --- hub ---
    for h in hubs:
        d = drives.get(h.link_node)
        if d is None or not h.hub_i3d or not h.node:
            continue
        parts.append(dict(
            key="%s|hub|%s|%s|0.000" % (d, h.hub_i3d, h.node),
            role="hub",
            drive=d, i3d=h.hub_i3d,
            src_kind="node", root_index=0, node=h.node,
            locx=h.offset * (1.0 if h.is_left else -1.0),
            scale=_parse_scale(h.scale),
            hide_lod=False,
        ))
    return parts


# ============================================================
# 放置 / 隐藏 / instance
# ============================================================

def _apply_placement(node, part):
    """把 *node* 放到 *part* 描述的 driveNode 上。返回更新后的完整路径。"""
    drive = part["drive"]
    if not cmds.objExists(node) or not cmds.objExists(drive):
        return node
    try:
        cur_parent = cmds.listRelatives(node, parent=True, fullPath=True)
        if not cur_parent or cur_parent[0] != drive:
            # parent 会导致路径改变，因此获取 parent 后的新完整路径
            res = cmds.parent(node, drive)
            if res:
                longs = cmds.ls(res[0], long=True)
                if longs:
                    node = longs[0]
    except Exception:
        pass
    try:
        cmds.setAttr(f"{node}.translateX", float(part["locx"]))
        cmds.setAttr(f"{node}.translateY", 0.0)
        cmds.setAttr(f"{node}.translateZ", 0.0)
        cmds.setAttr(f"{node}.rotateX", 0.0)
        cmds.setAttr(f"{node}.rotateY", 0.0)
        cmds.setAttr(f"{node}.rotateZ", float(part.get("rotz", 0.0)))
        s = part["scale"] if part["scale"] else (1.0, 1.0, 1.0)
        cmds.setAttr(f"{node}.scaleX", float(s[0]))
        cmds.setAttr(f"{node}.scaleY", float(s[1]))
        cmds.setAttr(f"{node}.scaleZ", float(s[2]))
    except Exception:
        pass
    # 导出 prep 用的 rim shader 参数（对应参考实现的 _i3d_rim_wd）
    if part.get("rim_wd"):
        _set_str_attr(node, '_i3d_rim_wd', part["rim_wd"])
    return node


def _instance_subtree(src_transform, tags=None, share_shape=True):
    """对 *src_transform* 做复制。

    share_shape=True : instanceLeaf=True （共享 mesh，默认）
    share_shape=False: instanceLeaf=False（独立 mesh，可单独 bake）
    """
    try:
        result = cmds.duplicate(src_transform, instanceLeaf=share_shape,
                                upstreamNodes=False)
        if isinstance(result, (list, tuple)):
            inst = result[0]
        else:
            inst = result
        inst = _long_name(inst)
    except Exception:
        return None
    if not inst or not cmds.objExists(inst):
        return None
    if tags:
        for node in _all_descendants(inst):
            for k, v in tags.items():
                _set_str_attr(node, k, v)
    return inst


def _hide_lod_and_mud(root):
    """隐藏 tire 的远 LOD mesh(lod1/lod2/...)和 mud 覆盖层。"""
    for node in [root] + _all_descendants(root):
        short = node.rsplit('|', 1)[-1].lower()
        if _FAR_LOD_RE.search(short) or 'mudmesh' in short:
            try:
                cmds.setAttr(f"{node}.visibility", 0)
            except Exception:
                pass
            try:
                _set_str_attr(node, '_i3d_invisible_in_ge', '1')
            except Exception:
                pass


def _ensure_template_group():
    if cmds.objExists(_TEMPLATE_GROUP):
        return _TEMPLATE_GROUP
    try:
        grp = cmds.createNode('transform', name=_TEMPLATE_GROUP)
        cmds.setAttr(f"{grp}.visibility", 0)
        try:
            cmds.setAttr(f"{grp}.hiddenInOutliner", 1)
        except Exception:
            pass
        return _TEMPLATE_GROUP
    except Exception:
        return None


# ============================================================
# 现有 wheel 扫描 / 清理
# ============================================================

def _find_existing_wheels(import_id):
    """返回所有属于 *import_id* 的 wheel 顶层 transform(完整路径)。"""
    all_tagged = []
    for o in cmds.ls(type='transform', long=True) or []:
        if _get_str_attr(o, '_i3d_wheel_import') != import_id:
            continue
        if _get_str_attr(o, '_i3d_wheel_key') is None:
            continue
        all_tagged.append(o)
    tagged_set = set(all_tagged)
    roots = []
    for o in all_tagged:
        parent = cmds.listRelatives(o, parent=True, fullPath=True)
        if not parent or parent[0] not in tagged_set:
            roots.append(o)
    return roots


def remove_wheels(import_id):
    """删除所有 *import_id* 的 wheel 顶层(递归删子树)。返回删除数量。"""
    roots = _find_existing_wheels(import_id)
    n = 0
    for r in roots:
        try:
            cmds.delete(r)
            n += 1
        except Exception:
            pass
    return n


# ============================================================
# 添加 parts
# ============================================================

def _add_parts(missing_parts, import_id, report, fs25_data_base=None,
               importer_func=None):
    """导入 template + instance 每个 missing part。

    阶段 2：分离 connector。普通 parts 走 template instance + _apply_placement
    （rim with bake_wd 用独立 shape 便于后续单独 bake）；connector 单独 import
    + instance（不做位置，留给 load_all_wheels 的 connector pass）。
    """
    connector_parts = [p for p in missing_parts if p.get("is_connector")]
    regular_parts = [p for p in missing_parts if not p.get("is_connector")]

    i3d_to_parts = {}
    for p in regular_parts:
        i3d_to_parts.setdefault(p["i3d"], []).append(p)

    template_group = _ensure_template_group()

    for i3d, parts in i3d_to_parts.items():
        try:
            roots = i3d_reference_loader.import_referenced_i3d(
                i3d, parent=None,
                tags={"_fs25_wheel_template": i3d},
                report=report,
                fs25_data_base=fs25_data_base,
                importer_func=importer_func,
            )
        except Exception as e:
            if report:
                report(f"Wheel i3d import failed ({i3d}): {e!r}", "WARNING")
            continue
        if not roots:
            if report:
                report(f"Wheel i3d import returned no roots: {i3d}", "WARNING")
            continue

        by_path = {}
        for root in roots:
            for o in [root] + _all_descendants(root):
                pth = _get_str_attr(o, 'i3d_node_path')
                if pth:
                    by_path[pth] = o

        for p in parts:
            src = None
            if p["src_kind"] == "root":
                ri = p.get("root_index", 0)
                if 0 <= ri < len(roots):
                    src = roots[ri]
            else:
                src = by_path.get(p["node"])
            if src is None or not cmds.objExists(src):
                if report:
                    report(f"Wheel source missing in template {i3d}: "
                           f"{p.get('node') or ('root[%d]' % p.get('root_index', 0))}",
                           "DEBUG")
                continue
            # rim with bake_wd 用独立 shape，方便后续 _bake_rim_part 单独改 mesh
            share = not p.get("bake_wd")
            inst = _instance_subtree(src, tags={
                "_i3d_wheel_of": p["drive"],
                "_i3d_wheel_import": import_id,
                "_i3d_wheel_role": p["role"],
            }, share_shape=share)
            if inst is None:
                continue
            _set_str_attr(inst, '_i3d_wheel_key', p["key"])
            inst = _apply_placement(inst, p)
            if p["hide_lod"]:
                _hide_lod_and_mud(inst)

        if template_group:
            for root in roots:
                try:
                    if cmds.objExists(root):
                        cmds.parent(root, template_group)
                except Exception:
                    pass

    # --- connector parts: import + instance，不做位置 ---
    if connector_parts:
        conn_i3d_to_parts = {}
        for p in connector_parts:
            conn_i3d_to_parts.setdefault(p["i3d"], []).append(p)
        for i3d, parts in conn_i3d_to_parts.items():
            try:
                roots = i3d_reference_loader.import_referenced_i3d(
                    i3d, parent=None,
                    tags={"_fs25_wheel_template": i3d},
                    report=report,
                    fs25_data_base=fs25_data_base,
                    importer_func=importer_func,
                )
            except Exception as e:
                if report:
                    report(f"Connector i3d import failed ({i3d}): {e!r}",
                           "WARNING")
                continue
            if not roots:
                continue
            by_path = {}
            for root in roots:
                for o in [root] + _all_descendants(root):
                    pth = _get_str_attr(o, 'i3d_node_path')
                    if pth:
                        by_path[pth] = o
            for p in parts:
                src = by_path.get(p["node"])
                if src is None or not cmds.objExists(src):
                    if report:
                        report(f"Connector source missing: {p['key']}", "DEBUG")
                    continue
                inst = _instance_subtree(src, tags={
                    "_i3d_wheel_of": p["drive"],
                    "_i3d_wheel_import": import_id,
                    "_i3d_wheel_role": "connector",
                }, share_shape=False)
                if inst is None:
                    continue
                _set_str_attr(inst, '_i3d_wheel_key', p["key"])
                # 不 apply_placement，等 load_all_wheels 的 connector pass
            if template_group:
                for root in roots:
                    try:
                        if cmds.objExists(root):
                            cmds.parent(root, template_group)
                    except Exception:
                        pass


# ============================================================
# 主入口
# ============================================================

def load_all_wheels(vehicle_xml_path, data_dir, import_id, config_index=0,
                    report=None, brand_index=0, dim_col=0,
                    fs25_data_base=None, importer_func=None):
    """加载一轮 wheel 配置到 *import_id*。返回本次应有 part 总数。

    - 增量更新:保留 key 匹配的 part(只重设位置/缩放),删除不再需要的,新增缺的
    - 每个 i3d 只 import 一次,后续 instance
    """
    specs = i3d_wheel_resolver.resolve_wheels(
        vehicle_xml_path, data_dir, config_index, dim_col, brand_index)
    hubs = i3d_wheel_resolver.resolve_hubs(vehicle_xml_path, data_dir)
    drives = _drive_object_map(vehicle_xml_path, import_id)
    # 新增：给没有 drive_node 的 spec 自动对位
    _auto_assign_drive_nodes(specs, drives, vehicle_xml_path, report=report)

    if report:
        report(f"Wheels: {len(specs)} spec(s), {len(hubs)} hub(s), {len(drives)} drive(s) resolved", "INFO")

    if not specs and not hubs:
        # 该配置没有任何 wheel;清掉旧的
        remove_wheels(import_id)
        return 0

    needed = _needed_parts(specs, hubs, drives)
    needed_by_key = {p["key"]: p for p in needed}

    # 1) 已存在的 part,按 key 分桶
    existing_roots = _find_existing_wheels(import_id)
    present_by_key = {}
    for root in existing_roots:
        k = _get_str_attr(root, '_i3d_wheel_key')
        if k:
            present_by_key.setdefault(k, []).append(root)

    # 2) 删除不再需要的
    removed = 0
    for k in list(present_by_key.keys()):
        if k in needed_by_key:
            continue
        for root in present_by_key.pop(k):
            try:
                cmds.delete(root)
                removed += 1
            except Exception:
                pass

    # 3) 保留的 part 重设位置/缩放
    kept = 0
    for p in needed:
        for root in present_by_key.get(p["key"], []):
            root = _apply_placement(root, p)
            if p["hide_lod"]:
                _hide_lod_and_mud(root)
            kept += 1

    # 4) 新增缺失的
    missing = [p for p in needed if p["key"] not in present_by_key]
    if missing:
        _add_parts(missing, import_id, report,
                   fs25_data_base=fs25_data_base,
                   importer_func=importer_func)

    # 5) rim bake pass：对 kept + added 的所有 rim part 走 bake / fallback
    rim_parts = [p for p in needed
                 if p["role"] in ("rim_outer", "rim_inner") and p.get("bake_wd")]
    if rim_parts:
        existing_by_key = {}
        for root in _find_existing_wheels(import_id):
            k = _get_str_attr(root, '_i3d_wheel_key')
            if k:
                existing_by_key.setdefault(k, root)
        for p in rim_parts:
            obj = existing_by_key.get(p["key"])
            if obj is not None:
                _bake_rim_part(obj, p)

    # 6) connector place pass：在 rim / tire 都 place 完，测 actual 跨度
    conn_parts = [p for p in needed if p.get("is_connector")]
    if conn_parts:
        existing_by_key = {}
        for root in _find_existing_wheels(import_id):
            k = _get_str_attr(root, '_i3d_wheel_key')
            if k:
                existing_by_key.setdefault(k, root)
        for p in conn_parts:
            obj = existing_by_key.get(p["key"])
            if obj is not None:
                _place_connector(obj, p)

    if report:
        report(f"Wheels: kept={kept}, added={len(missing)}, removed={removed}",
               "INFO")

    return len(needed)