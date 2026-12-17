"""Window controls and native drag/resize for the borderless management panel."""
from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtWidgets import QHBoxLayout, QMainWindow, QPushButton

from .panel_style import nav_icon


class PanelWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowFlag(Qt.FramelessWindowHint)

    def watch_frame(self, *surfaces):
        # Only the sidebar and the empty margins around the page initiate a drag.
        for surface in surfaces:
            surface.setMouseTracking(True)
            surface.installEventFilter(self)

    def window_buttons(self):
        row = QHBoxLayout()
        row.setSpacing(4)
        for name, icon, action in (
            ('最小化', 'M4 16h16', self.showMinimized),
            ('最大化或还原', 'M5 5h14v14H5z', self.toggle_maximized),
            ('关闭面板', 'M5 5l14 14 M19 5L5 19', self.close),
        ):
            button = QPushButton()
            button.setObjectName('windowControl')
            button.setAccessibleName(name)
            button.setToolTip(name)
            button.setIcon(nav_icon(icon))
            button.setIconSize(QSize(16, 16))
            button.clicked.connect(action)
            row.addWidget(button, 1)
        return row

    def toggle_maximized(self):
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def resize_edges(self, point):
        edges = Qt.Edge(0)
        if not self.isMaximized():
            if point.x() < 6:
                edges |= Qt.LeftEdge
            elif point.x() >= self.width() - 6:
                edges |= Qt.RightEdge
            if point.y() < 6:
                edges |= Qt.TopEdge
            elif point.y() >= self.height() - 6:
                edges |= Qt.BottomEdge
        return edges

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind not in (QEvent.MouseMove, QEvent.MouseButtonPress, QEvent.MouseButtonDblClick):
            return super().eventFilter(obj, event)
        edges = self.resize_edges(obj.mapTo(self, event.position().toPoint()))
        if kind == QEvent.MouseMove:
            if edges in (Qt.TopEdge | Qt.LeftEdge, Qt.BottomEdge | Qt.RightEdge):
                obj.setCursor(Qt.SizeFDiagCursor)
            elif edges in (Qt.TopEdge | Qt.RightEdge, Qt.BottomEdge | Qt.LeftEdge):
                obj.setCursor(Qt.SizeBDiagCursor)
            elif edges:
                obj.setCursor(Qt.SizeHorCursor if edges & (Qt.LeftEdge | Qt.RightEdge) else Qt.SizeVerCursor)
            else:
                obj.unsetCursor()
        elif event.button() == Qt.LeftButton:
            if edges:
                return self.windowHandle().startSystemResize(edges)
            if kind == QEvent.MouseButtonDblClick:
                self.toggle_maximized()
                return True
            return self.windowHandle().startSystemMove()
        return False
