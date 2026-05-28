# -*- coding: utf-8 -*-
"""
材质球排序管理器 (Unity版) — 最终优化版

修订历史：
  [#26] 重构底层逻辑：废弃破坏性的 polySplitVertex 和不可靠的 transferAttributes。
        改用“提取网格 (复制原模型并删除多余面)”的方案。
  [#27] 新增法线冻结与顶点缝合逻辑：
        - 拆分前强制 freezeNormal，保证边界法线 100% 还原；
        - Combine 后执行 polyMergeVertex，恢复无缝的连续拓扑。
  [#28] 严谨化更新：
        - 移除遗留死代码 get_shader_of_mesh。
        - 修复 shape 子串匹配潜藏 Bug，改为 startswith 绝对匹配。
        - 为 polyUnite 添加 try...finally 垃圾回收保护，避免报错产生残留碎片。
"""

import re
import maya.cmds as cmds
from maya import OpenMayaUI as omui

try:
    from PySide2 import QtWidgets, QtCore
    from shiboken2 import wrapInstance
except Exception:
    from PySide6 import QtWidgets, QtCore
    from shiboken6 import wrapInstance


COPY_SUFFIX = "_Rename"
DEFAULT_MAT_NAME = "lambert1"


def get_maya_main_window():
    ptr = omui.MQtUtil.mainWindow()
    return wrapInstance(int(ptr), QtWidgets.QWidget)


# ─────────────────────────────────────────────
# 工具
# ─────────────────────────────────────────────

def _get_sg_face_members(sg, shape_long):
    raw_members = cmds.sets(sg, query=True) or []
    members_long = cmds.ls(raw_members, long=True) or []
    return [
        m for m in members_long
        if m.startswith(shape_long + ".f[") or m == shape_long
    ]


def read_material_order_from_mesh(source_mesh):
    """读取模型的材质顺序，真实反映当前连接的材质"""
    shapes = cmds.listRelatives(source_mesh, shapes=True, fullPath=True) or []
    if not shapes:
        return []
    shape = shapes[0]

    all_sgs = cmds.listConnections(shape, type="shadingEngine") or []
    seen = set()
    sgs_unique = []
    for sg in all_sgs:
        if sg not in seen:
            seen.add(sg)
            sgs_unique.append(sg)

    sg_min_face = {}
    for sg in sgs_unique:
        members = _get_sg_face_members(sg, shape)
        min_face = float('inf')
        for member in members:
            if ".f[" not in member:
                min_face = 0
                break
            try:
                face_part = member.split(".f[")[1].rstrip("]")
                if ":" in face_part:
                    start = int(face_part.split(":")[0])
                else:
                    start = int(face_part)
                if start < min_face:
                    min_face = start
            except Exception:
                min_face = 0
                break
        sg_min_face[sg] = min_face if min_face != float('inf') else 0

    ordered_sgs = sorted(sgs_unique, key=lambda sg: sg_min_face.get(sg, 0))

    result = []
    for sg in ordered_sgs:
        # 直接查询 SG 节点的 surfaceShader 连接，一视同仁
        conns = cmds.listConnections(
            sg + ".surfaceShader", source=True, destination=False
        ) or []
        mats = cmds.ls(conns, materials=True) or []
        
        # 如果找到了材质，就用材质名；如果没连材质，就用 SG 自身的名字代替
        mat_name = mats[0] if mats else sg
        result.append((mat_name, sg))

    return result


# ─────────────────────────────────────────────
# 核心：按材质提取 Mesh (法线锁定 + 面删除)
# ─────────────────────────────────────────────

def extract_mesh_by_sg(source_mesh, sg_name, target_name):
    """复制原模型，锁定法线，并删除所有不属于指定 SG 的面"""
    shapes = cmds.listRelatives(source_mesh, shapes=True, fullPath=True) or []
    if not shapes:
        return None
    shape = shapes[0]

    members = cmds.sets(sg_name, query=True) or []
    if not members:
        return None
        
    sg_faces_expanded = cmds.filterExpand(members, sm=34, fullPath=True) or []
    
    # [#28] 修复潜在 Bug：使用 startswith 确保绝对匹配，防止同名 shape 前缀干扰
    sg_faces = [f for f in sg_faces_expanded if f.startswith(shape + ".f[")]
    
    if not sg_faces:
        return None

    sg_indices = set()
    for f in sg_faces:
        match = re.search(r'\.f\[(\d+)\]', f)
        if match:
            sg_indices.add(int(match.group(1)))

    # 1. 复制模型
    dup = cmds.duplicate(source_mesh, name=target_name)[0]
    dup_long = cmds.ls(dup, long=True)[0]
    dup_shape = cmds.listRelatives(dup_long, shapes=True, fullPath=True)[0]

    # 2. 【关键】锁定副本的法线，防止删面后发生重计算
    cmds.polyNormalPerVertex(dup_long, freezeNormal=True)

    # 3. 计算需要删除的面
    all_dup_faces = cmds.ls(dup_shape + ".f[*]", flatten=True, long=True)
    faces_to_delete = []
    
    for f in all_dup_faces:
        match = re.search(r'\.f\[(\d+)\]', f)
        if match:
            idx = int(match.group(1))
            if idx not in sg_indices:
                faces_to_delete.append(f)

    # 4. 删除多余面
    if faces_to_delete:
        cmds.delete(faces_to_delete)

    return dup_long


# ─────────────────────────────────────────────
# 核心: Combine (合并后缝合拓扑)
# ─────────────────────────────────────────────

def combine_in_order(source_mesh, shader_order, new_suffix):
    short_name = source_mesh.split("|")[-1]
    new_name   = short_name + new_suffix

    if cmds.objExists(new_name):
        cmds.delete(new_name)

    ordered_meshes = []
    missing_mats = []

    for (mat_name, sg_name) in shader_order:
        tmp_name = short_name + "_" + mat_name.replace(":", "_") + "_TMP"
        extracted = extract_mesh_by_sg(source_mesh, sg_name, tmp_name)
        if extracted and cmds.objExists(extracted):
            ordered_meshes.append(extracted)
        else:
            missing_mats.append(mat_name)

    if not ordered_meshes:
        cmds.warning("未提取到任何有效的材质网格片。")
        return None

    if len(ordered_meshes) < 2:
        cmds.warning("只匹配到单一材质，直接重命名。")
        single = ordered_meshes[0]
        parent_node = cmds.listRelatives(single, parent=True, fullPath=False)
        if parent_node:
            parented = cmds.parent(single, world=True)
            single = parented[0] if parented else single
        
        renamed = cmds.rename(single, new_name)
        cmds.select(renamed)
        cmds.inViewMessage(
            amg="⚠ 仅生成 <hl>{}</hl>（材质数 < 2）".format(new_name),
            pos="topCenter", fade=True
        )
        return renamed

    safe_children = []
    for child in ordered_meshes:
        parent_node = cmds.listRelatives(child, parent=True, fullPath=False)
        if parent_node:
            parented = cmds.parent(child, world=True)
            safe_children.append(parented[0] if parented else child)
        else:
            safe_children.append(child)

    combined_mesh = None
    try:
        # 1. 物理合并 (polyUnite)
        combined_result = cmds.polyUnite(
            *safe_children, name=new_name, constructionHistory=False
        ) or []
        combined_mesh = combined_result[0] if combined_result else None

        # 2. 【关键】缝合撕裂的顶点边界，还原原始连续拓扑
        if combined_mesh and cmds.objExists(combined_mesh):
            # 0.0001 的极小公差，确保只合并处于同一坐标的接缝顶点
            cmds.polyMergeVertex(combined_mesh, distance=0.0001, am=False, ch=False)
            
    except Exception as e:
        cmds.warning("合并过程失败: {}".format(e))
    finally:
        # [#28] 确保无论成功失败，都清理无用的临时碎片
        for child in safe_children:
            if cmds.objExists(child) and child != combined_mesh:
                try:
                    cmds.delete(child)
                except Exception:
                    pass

    if combined_mesh and cmds.objExists(combined_mesh):
        cmds.select(combined_mesh)
        cmds.inViewMessage(
            amg="✔ 已生成无缝重构网格 <hl>{}</hl>".format(new_name),
            pos="topCenter", fade=True
        )

    return combined_mesh


# ─────────────────────────────────────────────
# 核心: Separate
# ─────────────────────────────────────────────

def separate_by_material(source_mesh, shader_order, new_suffix):
    short_name = source_mesh.split("|")[-1]
    grp_name   = short_name + "_Separated"

    if cmds.objExists(grp_name):
        cmds.delete(grp_name)

    grp = cmds.group(empty=True, name=grp_name, world=True)
    created = []

    for mat_name, sg_name in shader_order:
        safe_mat = mat_name.replace(":", "_").replace("|", "_")
        mesh_name = safe_mat + "_mesh"
        
        extracted = extract_mesh_by_sg(source_mesh, sg_name, mesh_name)
        if extracted and cmds.objExists(extracted):
            parent_node = cmds.listRelatives(extracted, parent=True, fullPath=False)
            if parent_node:
                parented = cmds.parent(extracted, world=True)
                extracted = parented[0] if parented else extracted
                
            parented_to_grp = cmds.parent(extracted, grp)
            fp = parented_to_grp[0] if parented_to_grp else extracted
            created.append((fp, mat_name))

    if not created:
        cmds.delete(grp)
        return None, []

    cmds.select(grp)
    cmds.inViewMessage(
        amg="✔ 已拆分为 <hl>{}</hl> 个独立网格".format(len(created)),
        pos="topCenter", fade=True
    )
    return grp, created


# ─────────────────────────────────────────────
# UI
# ─────────────────────────────────────────────

class ShaderListWidget(QtWidgets.QListWidget):
    def __init__(self, parent=None):
        super(ShaderListWidget, self).__init__(parent)
        self.setDragDropMode(QtWidgets.QAbstractItemView.InternalMove)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.setAlternatingRowColors(True)
        self.setMinimumHeight(240)
        self.setToolTip("可拖拽调整顺序，或使用下方按钮")

    def dropEvent(self, event):
        super(ShaderListWidget, self).dropEvent(event)
        self._refresh_numbers()

    def _refresh_numbers(self):
        for i in range(self.count()):
            item = self.item(i)
            data = item.data(QtCore.Qt.UserRole)
            mat  = data[0] if data else "?"
            item.setText("{:02d}  {}".format(i + 1, mat))


class ShaderManagerUI(QtWidgets.QDialog):
    def __init__(self, parent=get_maya_main_window()):
        super(ShaderManagerUI, self).__init__(parent)
        self.setWindowTitle("材质球排序管理器 (Unity · Separate/Combine)")
        self.setMinimumWidth(480)
        self._source_mesh = None
        self._build_ui()

    def _build_ui(self):
        root = QtWidgets.QVBoxLayout(self)
        root.setSpacing(8)
        root.setContentsMargins(12, 12, 12, 12)

        mesh_row = QtWidgets.QHBoxLayout()
        mesh_row.addWidget(QtWidgets.QLabel("当前模型："))
        self.mesh_label = QtWidgets.QLabel("（未加载）")
        self.mesh_label.setStyleSheet("font-weight:bold;")
        mesh_row.addWidget(self.mesh_label, 1)
        root.addLayout(mesh_row)

        self.load_btn = QtWidgets.QPushButton("⟳  加载选中模型（读取材质顺序）")
        self.load_btn.setMinimumHeight(32)
        root.addWidget(self.load_btn)

        root.addWidget(QtWidgets.QLabel("材质顺序（Unity sub-mesh 顺序，可调整）："))
        self.list_widget = ShaderListWidget()
        root.addWidget(self.list_widget)

        btn_row = QtWidgets.QHBoxLayout()
        self.up_btn   = QtWidgets.QPushButton("▲  上移")
        self.down_btn = QtWidgets.QPushButton("▼  下移")
        btn_row.addWidget(self.up_btn)
        btn_row.addWidget(self.down_btn)
        root.addLayout(btn_row)

        line = QtWidgets.QFrame()
        line.setFrameShape(QtWidgets.QFrame.HLine)
        line.setFrameShadow(QtWidgets.QFrame.Sunken)
        root.addWidget(line)

        name_row = QtWidgets.QHBoxLayout()
        name_row.addWidget(QtWidgets.QLabel("副本后缀："))
        self.suffix_edit = QtWidgets.QLineEdit(COPY_SUFFIX)
        name_row.addWidget(self.suffix_edit, 1)
        root.addLayout(name_row)

        action_row = QtWidgets.QHBoxLayout()
        apply_btn = QtWidgets.QPushButton("应用")
        apply_btn.setMinimumHeight(36)
        apply_btn.setStyleSheet(
            "QPushButton{background:#3a7bd5;color:white;font-weight:bold;border-radius:4px;}"
            "QPushButton:hover{background:#4a8be5;}"
            "QPushButton:pressed{background:#2a6bc5;}"
        )
        sep_btn = QtWidgets.QPushButton("拆分")
        sep_btn.setMinimumHeight(36)
        sep_btn.setStyleSheet(
            "QPushButton{background:#5a9e6f;color:white;font-weight:bold;border-radius:4px;}"
            "QPushButton:hover{background:#6aae7f;}"
            "QPushButton:pressed{background:#4a8e5f;}"
        )
        action_row.addWidget(apply_btn)
        action_row.addWidget(sep_btn)
        root.addLayout(action_row)

        self.status_label = QtWidgets.QLabel("就绪")
        self.status_label.setStyleSheet("color:#aaa;font-size:14px;")
        root.addWidget(self.status_label)

        self.load_btn.clicked.connect(self.load_selected_mesh)
        self.up_btn.clicked.connect(self.move_up)
        self.down_btn.clicked.connect(self.move_down)
        apply_btn.clicked.connect(self.apply_order)
        sep_btn.clicked.connect(self.separate_order)

    def load_selected_mesh(self):
        sel = cmds.ls(selection=True, long=True)
        if not sel:
            self._set_status("请先在场景中选中一个模型", error=True)
            return

        self._source_mesh = sel[0]
        self.mesh_label.setText(self._source_mesh.split("|")[-1])
        self._set_status("正在读取材质顺序……")
        QtWidgets.QApplication.processEvents()

        try:
            mat_order = read_material_order_from_mesh(self._source_mesh)
        except Exception as e:
            self._set_status("读取失败：{}".format(e), error=True)
            return

        if not mat_order:
            self._set_status("未找到任何材质", error=True)
            return

        self.list_widget.clear()
        for i, (mat_name, sg_name) in enumerate(mat_order):
            item = QtWidgets.QListWidgetItem("{:02d}  {}".format(i + 1, mat_name))
            item.setData(QtCore.Qt.UserRole, (mat_name, sg_name))
            self.list_widget.addItem(item)

        self._set_status("已读取 {} 个材质".format(len(mat_order)))

    def _get_current_order(self):
        return [
            self.list_widget.item(i).data(QtCore.Qt.UserRole)
            for i in range(self.list_widget.count())
        ]

    def move_up(self):
        row = self.list_widget.currentRow()
        if row <= 0:
            return
        item = self.list_widget.takeItem(row)
        self.list_widget.insertItem(row - 1, item)
        self.list_widget.setCurrentRow(row - 1)
        self.list_widget._refresh_numbers()

    def move_down(self):
        row = self.list_widget.currentRow()
        if row < 0 or row >= self.list_widget.count() - 1:
            return
        item = self.list_widget.takeItem(row)
        self.list_widget.insertItem(row + 1, item)
        self.list_widget.setCurrentRow(row + 1)
        self.list_widget._refresh_numbers()

    def apply_order(self):
        if not self._source_mesh or not cmds.objExists(self._source_mesh):
            self._set_status("请先加载模型", error=True)
            return

        shader_order = self._get_current_order()
        suffix = self.suffix_edit.text().strip() or "_Rename"

        self._set_status("正在应用重构拓扑……")
        QtWidgets.QApplication.processEvents()

        result = None
        cmds.undoInfo(openChunk=True, chunkName="ShaderManager_Apply")
        try:
            result = combine_in_order(self._source_mesh, shader_order, suffix)
        except Exception as e:
            self._set_status("Combine 失败：{}".format(e), error=True)
            return
        finally:
            cmds.undoInfo(closeChunk=True)

        if result:
            self._set_status("✔ 完成，新模型：{}".format(result.split("|")[-1]))
        else:
            self._set_status("操作失败，请查看脚本编辑器", error=True)

    def separate_order(self):
        if not self._source_mesh or not cmds.objExists(self._source_mesh):
            self._set_status("请先加载模型", error=True)
            return

        shader_order = self._get_current_order()

        if len(shader_order) < 2:
            self._set_status(
                "模型只有 {} 个材质，无需拆分".format(len(shader_order)),
                error=True
            )
            return

        self._set_status("正在按材质无损拆分……")
        QtWidgets.QApplication.processEvents()

        grp, created = None, []
        cmds.undoInfo(openChunk=True, chunkName="ShaderManager_Separate")
        try:
            grp, created = separate_by_material(self._source_mesh, shader_order, "_Separated")
        except Exception as e:
            self._set_status("拆分失败：{}".format(e), error=True)
            return
        finally:
            cmds.undoInfo(closeChunk=True)

        if created:
            grp_short = grp.split("|")[-1] if grp else "?"
            self._set_status("✔ 已拆分为 {} 个 mesh，文件夹：{}".format(len(created), grp_short))
        else:
            self._set_status("拆分失败，请查看脚本编辑器", error=True)

    def closeEvent(self, event):
        super(ShaderManagerUI, self).closeEvent(event)

    def _set_status(self, msg, error=False):
        color = "#f55" if error else "#6f6"
        self.status_label.setStyleSheet("color:{};font-size:14px;".format(color))
        self.status_label.setText(msg)


def show():
    global shader_manager_win
    try:
        shader_manager_win.close()
        shader_manager_win.deleteLater()
    except Exception:
        pass
    shader_manager_win = ShaderManagerUI()
    shader_manager_win.show()


if __name__ == "__main__":
    show()