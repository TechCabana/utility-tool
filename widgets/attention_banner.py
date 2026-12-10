# widgets/attention_banner.py
"""The banner across the top of the window (card QEKju5pw): which backups failed,
were interrupted or are overdue, and a "Back up now" button.

It has no close button on purpose. It is not a message that was delivered, it is a
condition that is true: it stays while any backup needs attention and hides itself
the moment none does (`MainWindow.refresh_attention` decides; `utils/attention.py`
says which backups and with what words). Plain text only: a job name is user
text, and a QLabel in Auto mode would render `<b>` in it as markup.
"""
import html
from typing import Optional

from PySide6 import QtCore, QtWidgets

from utils.attention import Banner

BUSY_TIP = "A backup is already running"
IDLE_TIP = "Back up what needs attention now"


class AttentionBanner(QtWidgets.QFrame):
    """One frame: the sentence on the left, "Back up now" on the right. Hidden
    until `show_banner` is given something to say. Styled by the sheet
    (`QFrame#AttentionBanner`, tokens only; `severity` "error" or "warn" picks the
    stripe), never inline."""

    back_up_requested = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("AttentionBanner")
        self.setProperty("severity", "error")
        self._busy = False

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(14, 10, 12, 10)
        layout.setSpacing(12)

        self.label = QtWidgets.QLabel()
        self.label.setObjectName("AttentionText")
        self.label.setTextFormat(QtCore.Qt.PlainText)
        self.label.setWordWrap(True)
        self.label.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Preferred)
        layout.addWidget(self.label, 1)

        self.button = QtWidgets.QPushButton("Back up now")
        self.button.setObjectName("Secondary")
        self.button.setFocusPolicy(QtCore.Qt.StrongFocus)
        # Outside a dialog a QPushButton answers Space but not Enter, unless it
        # is autoDefault: this is a button, so both keys press it.
        self.button.setAutoDefault(True)
        self.button.setAccessibleName("Back up now")
        self.button.clicked.connect(self.back_up_requested)
        layout.addWidget(self.button, 0, QtCore.Qt.AlignVCenter)

        self._apply_busy()
        self.setVisible(False)

    def show_banner(self, banner: Optional[Banner]) -> None:
        """Show `banner`, or hide the frame when it is None. Replaces the text,
        the stripe colour, the tooltip and the accessible texts in one go; never
        moves focus."""
        if banner is None:
            self.setVisible(False)
            return
        self.label.setText(banner.text)
        self.setAccessibleName(f"Attention: {banner.text}")
        self.setAccessibleDescription("; ".join(banner.details))
        # A tooltip that might be rich text is rendered as HTML: escape the job
        # names and reasons so a name like "<b>x" stays text.
        tip = "<div>" + "<br>".join(html.escape(line) for line in banner.details) + "</div>"
        self.setToolTip(tip)
        self.label.setToolTip(tip)
        self.button.setAccessibleDescription(banner.text)
        if self.property("severity") != banner.severity:
            self.setProperty("severity", banner.severity)
            self.style().unpolish(self)      # a property change after the sheet was
            self.style().polish(self)        # applied needs the style re-matched
        self.setVisible(True)

    def set_busy(self, busy: bool) -> None:
        """Disable "Back up now" while an operation runs (the Backup page allows
        one at a time), and say why."""
        self._busy = busy
        self._apply_busy()

    def _apply_busy(self) -> None:
        """Mirror `_busy` onto the button's enabled state and tooltip."""
        self.button.setEnabled(not self._busy)
        self.button.setToolTip(BUSY_TIP if self._busy else IDLE_TIP)
