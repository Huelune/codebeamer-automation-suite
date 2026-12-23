from __future__ import annotations

import unittest

from src.gui.styles import DEFAULT_GUI_THEME
from src.gui.styles import build_gui_stylesheet
from src.gui.styles import normalize_gui_theme_name
from tests.gui_widget_cleanup import tearDownModule  # noqa: F401


class GuiStylesTest(unittest.TestCase):
    def test_normalize_gui_theme_name_falls_back_to_default(self) -> None:
        self.assertEqual(normalize_gui_theme_name(None), DEFAULT_GUI_THEME)
        self.assertEqual(normalize_gui_theme_name(""), DEFAULT_GUI_THEME)
        self.assertEqual(normalize_gui_theme_name("unknown"), DEFAULT_GUI_THEME)
        self.assertEqual(normalize_gui_theme_name("kepico"), DEFAULT_GUI_THEME)

    def test_build_gui_stylesheet_includes_igloo_palette_overrides(self) -> None:
        stylesheet = build_gui_stylesheet("igloo")

        self.assertIn("#0B6E70", stylesheet)
        self.assertIn("#16B3AC", stylesheet)
        self.assertIn("QPushButton#primary_button", stylesheet)
        self.assertIn("QPushButton#mode_toggle", stylesheet)
        self.assertIn("QPushButton#application_nav_button:checked", stylesheet)
        self.assertIn("QPushButton#application_navigation_toggle", stylesheet)
        self.assertIn('application_nav_button[navigationCollapsed="true"]', stylesheet)
        self.assertIn("QFrame#application_placeholder_card", stylesheet)
        self.assertIn("QFrame#settings_category_navigation", stylesheet)
        self.assertIn("QPushButton#settings_category_button:checked", stylesheet)
        self.assertIn("QFrame#tracker_workspace_panel", stylesheet)
        self.assertIn("QTreeWidget#tracker_item_tree", stylesheet)
        self.assertIn("QPushButton#tracker_id_copy_button", stylesheet)
        self.assertIn("QLabel#tracker_editor_status", stylesheet)
        self.assertIn("QDialog#tracker_delete_dialog", stylesheet)
        self.assertIn("QDialog#tracker_item_create_dialog", stylesheet)
        self.assertIn("QFrame#activity_summary_card", stylesheet)
        self.assertIn("QDialog#activity_history_clear_dialog", stylesheet)

    def test_every_dialog_keeps_light_background_on_dark_os_palette(self) -> None:
        # 배경을 정하지 않으면 OS 어두운 모드에서 어두운 배경에 어두운 글자가 된다.
        from PySide6.QtGui import QColor
        from PySide6.QtGui import QPalette
        from PySide6.QtWidgets import QApplication
        from PySide6.QtWidgets import QDialog
        from PySide6.QtWidgets import QMessageBox

        app = QApplication.instance() or QApplication([])
        old_palette, old_sheet = app.palette(), app.styleSheet()
        dark = QPalette()
        dark.setColor(QPalette.ColorRole.Window, QColor("#202020"))
        app.setPalette(dark)
        try:
            for theme in ("kefico", "igloo"):
                app.setStyleSheet(build_gui_stylesheet(theme))
                for dialog in (QDialog(), QMessageBox()):
                    dialog.resize(200, 100)
                    color = dialog.grab().toImage().pixelColor(2, 2)
                    self.assertGreater(color.lightness(), 200, (theme, type(dialog)))
        finally:
            app.setStyleSheet(old_sheet)
            app.setPalette(old_palette)

    def test_build_gui_stylesheet_defaults_to_kefico_when_theme_is_invalid(self) -> None:
        default_stylesheet = build_gui_stylesheet(DEFAULT_GUI_THEME)
        invalid_stylesheet = build_gui_stylesheet("nope")

        self.assertEqual(invalid_stylesheet, default_stylesheet)
        self.assertIn("QWidget#application_shell_root", default_stylesheet)
        self.assertIn("QLabel#settings_dirty_badge", default_stylesheet)

    def test_build_gui_stylesheet_includes_table_readability_rules(self) -> None:
        stylesheet = build_gui_stylesheet("kefico")

        self.assertIn("QTableWidget::item", stylesheet)
        self.assertIn("QTableWidget:disabled", stylesheet)
        self.assertIn("QHeaderView::section:vertical", stylesheet)
        self.assertIn("QTableCornerButton::section", stylesheet)
        self.assertIn("color: #13263A;", stylesheet)

    def test_build_gui_stylesheet_includes_visible_checkbox_states(self) -> None:
        stylesheet = build_gui_stylesheet("kefico")

        self.assertIn("QCheckBox::indicator {", stylesheet)
        self.assertIn("QCheckBox::indicator:checked {", stylesheet)
        self.assertIn("QCheckBox::indicator:checked:disabled {", stylesheet)
        self.assertIn("QTableWidget QCheckBox", stylesheet)
        self.assertIn("checkmark.svg", stylesheet)

    def test_spin_box_buttons_are_stacked_and_draw_arrows(self) -> None:
        # 버튼 스타일이 없으면 windows11 스타일에서 버튼이 깨져 보인다.
        from PySide6.QtWidgets import QApplication
        from PySide6.QtWidgets import QDoubleSpinBox
        from PySide6.QtWidgets import QSpinBox
        from PySide6.QtWidgets import QStyle
        from PySide6.QtWidgets import QStyleOptionSpinBox

        app = QApplication.instance() or QApplication([])
        old_sheet = app.styleSheet()
        try:
            for theme in ("kefico", "igloo"):
                app.setStyleSheet(build_gui_stylesheet(theme))
                for spin in (QSpinBox(), QDoubleSpinBox()):
                    spin.resize(200, 30)
                    image = spin.grab().toImage()
                    option = QStyleOptionSpinBox()
                    spin.initStyleOption(option)
                    up, down = (
                        spin.style().subControlRect(
                            QStyle.ComplexControl.CC_SpinBox, option, control, spin
                        )
                        for control in (
                            QStyle.SubControl.SC_SpinBoxUp,
                            QStyle.SubControl.SC_SpinBoxDown,
                        )
                    )
                    with self.subTest(theme=theme, widget=type(spin).__name__):
                        self.assertEqual((up.left(), up.width()), (down.left(), 20))
                        self.assertLess(up.bottom(), down.top())
                        for rect in (up, down):
                            center = image.copy(rect.adjusted(4, 1, -4, -1))
                            darkest = min(
                                center.pixelColor(x, y).lightness()
                                for x in range(center.width())
                                for y in range(center.height())
                            )
                            self.assertLess(darkest, 200)
        finally:
            app.setStyleSheet(old_sheet)

    def test_build_gui_stylesheet_uses_igloo_checkbox_colors(self) -> None:
        stylesheet = build_gui_stylesheet("igloo")

        self.assertIn("border-color: #0B6E70;", stylesheet)
        self.assertIn("background-color: #0B6E70;", stylesheet)


if __name__ == "__main__":
    unittest.main()
