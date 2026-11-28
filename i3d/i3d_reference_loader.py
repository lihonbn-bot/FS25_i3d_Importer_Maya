"""
i3d_reference_loader.py — 二次导入外部 i3d 到当前 Maya 场景(Maya 版)

用于 wheel / crawler 加载时导入 tire / rim / connector / crawler 等外部 i3d。
与主 importer.import_i3d 的区别:
  - 走 is_sub_import=True 模式(不创建 import group、不 frame view、不递归加载 wheel)
  - 返回新建的顶层 transform 列表,交给调用者 parent 到 driveNode
  - 可选打标签(自定义属性)以便后续识别 / 清理
"""

import os

import maya.cmds as cmds


def _all_transforms():
    return set(cmds.ls(type='transform', long=True) or [])


def _tag_tree(root, tags):
    """给 root 及其所有后代打字符串标签(自定义属性)。"""
    if not tags:
        return
    stack = [root]
    while stack:
        node = stack.pop()
        for k, v in tags.items():
            try:
                if not cmds.attributeQuery(k, node=node, exists=True):
                    cmds.addAttr(node, longName=k, dataType='string')
                cmds.setAttr(f"{node}.{k}", str(v), type='string')
            except Exception:
                pass
        children = cmds.listRelatives(node, children=True, type='transform',
                                       fullPath=True) or []
        stack.extend(children)

def _apply_material_custom_props(filepath, report=None):
    """从 i3d XML 读每个 <Material> 的 custom 属性，写到 Maya 侧对应材质上。

    i3d 结构（示例）：
        <Material name="united_mat"
                  customShaderId="3"
                  customShaderVariation="colorMask">
            <CustomParameter name="colorMat0"></CustomParameter>
            <CustomParameter name="colorMat1">defaultText</CustomParameter>
        </Material>

    写入 Maya 材质的 string 属性（材质名规律由 importer 决定，按以下顺序尝试）：
        <name>_shader  →  <name>_mat_shader  →  <name>  →  <name>_mat

    属性：
        customShaderId             <- @customShaderId
        customShaderVariation      <- @customShaderVariation
        customParameter_<cpName>   <- <CustomParameter name=...> 的 text（空则 default）

    返回写入的属性数量。无自定义属性的材质跳过。
    """
    import xml.etree.ElementTree as ET
    if not filepath or not os.path.isfile(filepath):
        return 0
    try:
        root = ET.parse(filepath).getroot()
    except Exception as e:
        if report:
            try:
                report("DEBUG", f"custom props: parse {filepath} failed: {e!r}")
            except Exception:
                pass
        return 0

    def _find_maya_mat(i3d_name):
        for cand in (f"{i3d_name}_shader", f"{i3d_name}_mat_shader",
                     i3d_name, f"{i3d_name}_mat"):
            if cmds.objExists(cand):
                return cand
        return None

    def _write_str(node, attr, value):
        try:
            if not cmds.attributeQuery(attr, node=node, exists=True):
                cmds.addAttr(node, longName=attr, dataType='string')
            cmds.setAttr(f"{node}.{attr}", str(value), type='string')
            return True
        except Exception:
            return False

    n = 0
    for mat in root.iter('Material'):
        name = mat.get('name')
        if not name:
            continue
        maya_mat = _find_maya_mat(name)
        if maya_mat is None:
            continue

        # 1) Material attributes
        for attr in ("customShaderId", "customShaderVariation"):
            v = mat.get(attr)
            if v is None:
                continue
            if _write_str(maya_mat, attr, v):
                n += 1

        # 2) CustomParameter children
        for cp in mat.iter('CustomParameter'):
            pname = cp.get('name')
            if not pname:
                continue
            text = (cp.text or '').strip()
            if not text:
                text = (cp.get('default') or '').strip()
            if not text:
                # 有 name 但既无 text 也无 default：仍写一个空串，
                # 让 _wheel_mat_prop 能读到"存在这个 param"的语义
                text = ""
            if _write_str(maya_mat, f"customParameter_{pname}", text):
                n += 1

    if report and n > 0:
        try:
            report("DEBUG", f"custom props: {os.path.basename(filepath)} "
                            f"-> {n} attr(s)")
        except Exception:
            pass
    return n


def import_referenced_i3d(filepath, parent=None, tags=None, report=None,
                          fs25_data_base=None, importer_func=None):
    """二次导入一个 i3d 文件,返回新创建的顶层 transform 完整路径列表。

    参数:
        filepath          - 要导入的 .i3d 完整路径
        parent            - 可选,新顶层 transform 会 parent 到它下面(保留世界变换)
        tags              - 可选 dict,给新对象打上自定义字符串属性,便于后续识别/清理
        report            - 可选日志函数,callable(level_str, msg_str)
        fs25_data_base    - FS25 游戏根目录;不传则用空字符串(不解析 $data/)

    返回:
        list[str] — 新建的顶层 transform 完整路径列表([] 表示失败或空文件)
    """
    if not filepath or not os.path.isfile(filepath):
        if report:
            report("WARNING", f"Referenced i3d not found: {filepath}")
        return []

    def _report(level, msg):
        if report:
            try:
                report(msg, level)
            except Exception:
                try:
                    print(f"[ref-import] {level}: {msg}")
                except Exception:
                    pass
        else:
            try:
                print(f"[ref-import] {level}: {msg}")
            except Exception:
                pass

    before = _all_transforms()

    # 优先使用外部注入的回调（绕过 Maya exec() 环境无法 import i3d_importer 的限制）
    if importer_func is not None:
        _imp_func = importer_func
    else:
        try:
            from i3d_importer import import_i3d as _imp_func
        except ImportError:
            try:
                import i3d_importer as _imp
                _imp_func = _imp.import_i3d
            except Exception as e:
                _report("WARNING", f"cannot import i3d_importer: {e!r}")
                return []

    try:
        _imp_func(
            filepath,
            fs25_data_base or "",
            auto_hide_invisible_shapes=False,
            terrain_lod='OFF',
            frame_view=False,
            import_lights=False,
            import_cameras=False,
            import_wheels=False,
            import_crawlers=False,
            config_xml_path=None,
            is_sub_import=True,
            log=lambda line: _report("INFO", line[11:] if line.startswith("[FS25 i3d] ") else line),
        )
    except Exception as e:
        _report("WARNING", f"Referenced i3d import failed ({filepath}): {e!r}")
        return []

    after = _all_transforms()
    new_transforms = list(after - before)
    if not new_transforms:
        return []

    new_set = set(new_transforms)
    roots = []
    for t in new_transforms:
        p = cmds.listRelatives(t, parent=True, fullPath=True)
        if not p or p[0] not in new_set:
            roots.append(t)

    if tags:
        for r in roots:
            _tag_tree(r, tags)

    # 应用 i3d <Material> 的 custom 属性到 Maya 材质（rim / connector bake 依赖）
    _apply_material_custom_props(filepath, report=_report)

    if parent and cmds.objExists(parent):
        for r in roots:
            try:
                world = cmds.xform(r, query=True, matrix=True, worldSpace=True)
                cmds.parent(r, parent)
                cmds.xform(r, matrix=world, worldSpace=True)
            except Exception as e:
                _report("WARNING", f"parent {r} -> {parent} failed: {e!r}")

    _report("INFO", f"Referenced i3d loaded: {os.path.basename(filepath)} "
                    f"({len(roots)} root(s), {len(new_transforms)} node(s))")
    return roots