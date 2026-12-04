"""The Fan curves tab: an 8-point curve per fan and profile, presets, and "Apply".

CurveModel holds the curves being edited and has no widgets, so its rules can be tested alone:
- A fan the user has not touched follows the saved curve. rog-fand rewrites the saved Performance
  curve every time the floors change; an editor that kept its first copy showed "Unsaved edits"
  nobody made, and Apply would have written the service's raised curve as the user's own.
- Curves are edited in percent and sent as PWM (0-255). Two PWM values can show the same percent,
  so each sent value is held between its neighbours: a curve that looks valid is valid.
"""
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
                               QPushButton, QScrollArea, QSizePolicy, QSpinBox, QVBoxLayout, QWidget)

import rogcore as core
from fan_auto import WARN_CSS, lock_note, note_label

FAN_LABELS = (("cpu", "CPU"), ("gpu", "GPU"), ("mid", "Middle"))
TMIN, TMAX = 30, 100
CURVE = QColor("#1f78d1")


def pct_of(pwm):
    return round(pwm * 100 / 255)


class CurveModel:
    """The curves in the editor: per fan a list of [temp C, percent, pwm or None]. `pwm` is the saved
    value while the percent is untouched, so an unchanged point is sent back exactly."""

    def __init__(self):
        self.stored = None        # core.read_stored_curves()
        self.profile = None
        self.ed = None
        self.touched = set()      # fans the user edited since they were last loaded
        self.loaded = {}          # fan -> the saved points it was loaded from

    @staticmethod
    def from_pwm(points):
        return [[t, pct_of(w), w] for t, w in points]

    def saved(self, fan):
        return ((self.stored or {}).get(self.profile, {}).get(fan) or {}).get("points")

    def load(self, profile=None, fans=core.FANS):
        """Take the saved curves (all fans, or some) and forget the edits to them."""
        if profile is not None:
            self.profile = profile
        self.ed = self.ed or {}
        for f in fans:
            points = [list(p) for p in self.saved(f)]
            self.ed[f] = self.from_pwm(points)
            self.loaded[f] = points
            self.touched.discard(f)

    def load_curves(self, curves):
        """A preset: every fan now differs from what is saved by the user's choice."""
        self.ed = {f: self.from_pwm(curves[f]) for f in core.FANS}
        self.touched = set(core.FANS)

    def set_stored(self, stored):
        """A fresh read of the saved curves. Returns the fans that were reloaded because their
        saved curve changed while the user had not edited them."""
        self.stored = stored
        if not stored or self.ed is None:
            return set()
        reloaded = set()
        for f in core.FANS:
            points = [list(p) for p in self.saved(f)]
            if points == self.loaded.get(f):
                continue
            if f in self.touched and self.send_pts(f) != self.loaded.get(f):
                continue                    # real edits stay; "Unsaved edits" is true for them
            self.load(fans=[f])
            reloaded.add(f)
        return reloaded

    def applied(self, fans):
        """These fans were written: they follow the saved curve again from its next read."""
        for f in fans:
            self.touched.discard(f)
            self.loaded[f] = None

    def clamp_point(self, f, i, t, v):
        a = self.ed[f]
        t, v = round(t), round(v)
        t = max(a[i - 1][0] + 1 if i > 0 else TMIN, min(a[i + 1][0] - 1 if i < 7 else TMAX, t))
        t = max(TMIN + i, min(TMAX - (7 - i), t))
        v = max(a[i - 1][1] if i > 0 else 0, min(a[i + 1][1] if i < 7 else 100, v))
        return t, v

    def set_point(self, f, i, t, v):
        p = self.ed[f][i]
        nt, nv = self.clamp_point(f, i, t, v)
        if nv != p[1]:
            p[2] = None     # percent edited: pwm is recomputed from it; otherwise the saved pwm is kept
        if (nt, nv) != (p[0], p[1]):
            self.touched.add(f)
        p[0], p[1] = nt, nv

    def send_pts(self, f):
        """[[temp, pwm], ...] to apply. A point whose percent was edited gets round(percent * 2.55),
        held between the point before it and the next point that still has its saved pwm: saved 131
        shows 51 %, and a neighbour typed as 51 % must not be sent as 130 ("pwm must not decrease")."""
        points, out = self.ed[f], []
        for i, (t, pct, pwm) in enumerate(points):
            if pwm is None:
                pwm = round(pct * 255 / 100)
                above = next((q[2] for q in points[i + 1:] if q[2] is not None), 255)
                pwm = max(out[-1][1] if out else 0, min(pwm, above))
            out.append([t, pwm])
        return out

    def is_dirty(self, f):
        """The user changed this fan and it now differs from what is saved."""
        saved = self.saved(f)
        return bool(saved) and f in self.touched and self.send_pts(f) != [list(p) for p in saved]

    def any_dirty(self):
        return bool(self.ed) and any(self.is_dirty(f) for f in core.FANS)

    def warnings(self, active):
        w = []
        if not self.ed:
            return w
        if self.profile == "performance":
            if any(62 <= p[0] <= 70 and p[1] < 70 for p in self.ed["mid"]):
                w.append("The calibrated light-load curve uses 70% middle fan from 62 °C.")
            if any(p[0] >= 72 and p[1] < 80 for fan in core.FANS for p in self.ed[fan]):
                w.append("The calibrated heavy-load curve reaches 80% on all three fans at 72 °C.")
        if self.profile != active:
            w.append("Editing %s, which is not the active profile (%s). The change takes effect when %s is selected."
                     % (self.profile, "n/a" if active is None else active, self.profile))
        return w


class CurveWidget(QWidget):
    dragged = Signal(int, float, float)   # point index, temperature C, speed %
    PL, PR, PT, PB = 40, 10, 10, 40

    def __init__(self, parent=None):
        super().__init__(parent)
        self.points = []           # list of [temp, pct, pwm]
        self._drag = None
        self.setMinimumSize(300, 170)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setCursor(Qt.ArrowCursor)

    def sizeHint(self):
        return QSize(400, 210)

    def set_points(self, pts):
        self.points = pts
        self.update()

    def _plot(self):
        return QRectF(self.PL, self.PT, max(1, self.width() - self.PL - self.PR), max(1, self.height() - self.PT - self.PB))

    def x_of(self, t):
        r = self._plot()
        return r.left() + (t - TMIN) / (TMAX - TMIN) * r.width()

    def y_of(self, v):
        r = self._plot()
        return r.top() + (100 - v) / 100 * r.height()

    def point_pos(self, i):
        """Pixel position (float QPointF) of point i, in widget coordinates."""
        return QPointF(self.x_of(self.points[i][0]), self.y_of(self.points[i][1]))

    def value_at(self, x, y):
        r = self._plot()
        return TMIN + (x - r.left()) / r.width() * (TMAX - TMIN), 100 - (y - r.top()) / r.height() * 100

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        pal = self.palette()
        r = self._plot()
        p.fillRect(r, pal.base())
        grid = QColor(pal.mid().color())
        small = QFont(self.font())
        small.setPointSizeF(max(7.0, small.pointSizeF() * 0.85))
        p.setFont(small)
        for v in range(0, 101, 25):
            y = self.y_of(v)
            pen = QPen(grid, 1, Qt.DashLine if v == 100 else Qt.SolidLine)
            p.setPen(pen)
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            p.setPen(pal.windowText().color())
            p.drawText(QRectF(0, y - 8, self.PL - 5, 16), Qt.AlignRight | Qt.AlignVCenter, "%d%%" % v)
        for t in range(TMIN, TMAX + 1, 10):
            x = self.x_of(t)
            p.setPen(QPen(grid, 1))
            p.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))
            p.setPen(pal.windowText().color())
            p.drawText(QRectF(x - 20, r.bottom() + 2, 40, 14), Qt.AlignCenter, str(t))
        p.drawText(QRectF(r.left(), r.bottom() + 18, r.width(), 14), Qt.AlignRight | Qt.AlignVCenter, "temperature (C)")
        p.setPen(QPen(grid, 1))
        p.drawRect(r)
        if self.points:
            poly = QPolygonF([QPointF(self.x_of(q[0]), self.y_of(q[1])) for q in self.points])
            p.setPen(QPen(CURVE, 2))
            p.drawPolyline(poly)
            for i, q in enumerate(self.points):
                p.setPen(QPen(pal.base().color(), 2))
                p.setBrush(CURVE.lighter(130) if i == self._drag else CURVE)
                p.drawEllipse(QPointF(self.x_of(q[0]), self.y_of(q[1])), 6, 6)
        p.end()

    def _hit(self, pos):
        best, bd = None, 14 * 14
        for i in range(len(self.points)):
            c = self.point_pos(i)
            d = (c.x() - pos.x()) ** 2 + (c.y() - pos.y()) ** 2
            if d <= bd:
                best, bd = i, d
        return best

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag = self._hit(e.position())
            if self._drag is not None:
                self.setCursor(Qt.ClosedHandCursor)
                self.update()

    def mouseMoveEvent(self, e):
        if self._drag is not None:
            t, v = self.value_at(e.position().x(), e.position().y())
            self.dragged.emit(self._drag, t, v)
        else:
            self.setCursor(Qt.OpenHandCursor if self._hit(e.position()) is not None else Qt.ArrowCursor)

    def mouseReleaseEvent(self, _e):
        self._drag = None
        self.setCursor(Qt.ArrowCursor)
        self.update()


class CurveEditor(QScrollArea):
    """The tab. It never runs anything itself: applyRequested carries (name, body, label) jobs for
    the window's action runner, and `lock(profile)` (the window's) says why a profile cannot be
    applied to now, from the cached service sample."""
    applyRequested = Signal(list)
    message = Signal(str)             # for the window's "Last result" box

    def __init__(self, lock=lambda profile: None, notes=lambda profile: [], parent=None):
        super().__init__(parent)
        self.lock, self.notes = lock, notes
        self.model = CurveModel()
        self.active_prof = None
        self.built = False
        self.busy = False
        self.preset_sig = None
        self.preset_data = {"builtin": {}, "custom": {}}
        self.charts, self.spins, self.dirty_lbl, self.en_lbl, self.apply_btns = {}, {}, {}, {}, {}
        self.buttons = []             # disabled while the window runs an action
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.NoFrame)
        w = QWidget()
        self.setWidget(w)
        lay = QVBoxLayout(w)
        self.edmsg = QLabel("")
        self.edmsg.setWordWrap(True)
        lay.addWidget(self.edmsg)
        self.edmain = QWidget()
        lay.addWidget(self.edmain)
        lay.addStretch(1)
        m = QVBoxLayout(self.edmain)
        m.setContentsMargins(0, 0, 0, 0)

        row = QHBoxLayout()
        row.addWidget(QLabel("Profile:"))
        self.prof_combo = QComboBox()
        for n in core.PROFILES:
            self.prof_combo.addItem(n, n)
        self.prof_combo.activated.connect(self.on_profile_chosen)
        row.addWidget(self.prof_combo)
        self.edact = QLabel("")
        row.addWidget(self.edact)
        row.addStretch(1)
        m.addLayout(row)
        self.curve_lock = lock_note()
        m.addWidget(self.curve_lock)
        self.warn_labels = []
        for _ in range(4):
            l = QLabel("")
            l.setWordWrap(True)
            l.setStyleSheet(WARN_CSS)
            l.hide()
            m.addWidget(l)
            self.warn_labels.append(l)

        fans = QHBoxLayout()
        m.addLayout(fans)
        for f, label in FAN_LABELS:
            col = QVBoxLayout()
            head = QHBoxLayout()
            head.addWidget(QLabel("<b>%s fan</b>" % label))
            dv = QLabel("Unsaved edits")
            dv.setStyleSheet(WARN_CSS)
            dv.hide()
            head.addWidget(dv)
            en = QLabel("")
            head.addWidget(en)
            head.addStretch(1)
            ap = self.button("Apply", lambda _=False, fan=f: self.apply_fans([fan]))
            head.addWidget(ap)
            col.addLayout(head)
            chart = CurveWidget()
            chart.dragged.connect(lambda i, t, v, fan=f: self.on_drag(fan, i, t, v))
            col.addWidget(chart, 1)
            grid = QGridLayout()
            grid.setSpacing(3)
            sp_list = []
            for i in range(8):
                a, b = QSpinBox(), QSpinBox()
                a.setRange(TMIN, TMAX)
                b.setRange(0, 100)
                a.setSuffix(" C")
                b.setSuffix(" %")
                for x in (a, b):
                    x.setKeyboardTracking(False)
                a.setToolTip("Point %d temperature (C)" % (i + 1))
                b.setToolTip("Point %d speed (%%)" % (i + 1))
                a.valueChanged.connect(lambda v, fan=f, i=i: self.on_spin(fan, i, "t", v))
                b.valueChanged.connect(lambda v, fan=f, i=i: self.on_spin(fan, i, "p", v))
                grid.addWidget(a, i % 4, (i // 4) * 2)
                grid.addWidget(b, i % 4, (i // 4) * 2 + 1)
                sp_list.append((a, b))
            col.addLayout(grid)
            fans.addLayout(col, 1)
            self.charts[f], self.spins[f], self.dirty_lbl[f], self.en_lbl[f], self.apply_btns[f] = chart, sp_list, dv, en, ap

        row = QHBoxLayout()
        self.apply_all = self.button("Apply all three", lambda: self.apply_fans([f for f, _ in FAN_LABELS]))
        row.addWidget(self.apply_all)
        row.addWidget(self.button("Reload from saved", self.on_reload))
        self.eddirty = QLabel("Unsaved edits")
        self.eddirty.setStyleSheet(WARN_CSS)
        self.eddirty.hide()
        row.addWidget(self.eddirty)
        row.addStretch(1)
        m.addLayout(row)
        m.addWidget(note_label("Drag points, or type values. Temperature in C, speed in %. Applying runs asusctl for the chosen profile."))

        line = QFrame()
        line.setFrameShape(QFrame.HLine)
        m.addWidget(line)
        row = QHBoxLayout()
        row.addWidget(QLabel("<b>Presets</b>"))
        self.psel = QComboBox()
        self.psel.setMinimumWidth(200)
        self.psel.currentIndexChanged.connect(lambda _i: self.update_delete())
        row.addWidget(self.psel)
        row.addWidget(self.button("Load preset into editor", self.on_preset_load))
        self.pdel = self.button("Delete custom preset", self.on_preset_delete)
        row.addWidget(self.pdel)
        row.addWidget(note_label("Loading only fills the editor; nothing is applied."), 1)
        m.addLayout(row)
        row = QHBoxLayout()
        self.pname = QLineEdit()
        self.pname.setMaxLength(32)
        self.pname.setPlaceholderText("Preset name")
        self.pname.setMaximumWidth(240)
        row.addWidget(self.pname)
        row.addWidget(self.button("Save as preset", self.on_preset_save))
        row.addWidget(note_label("Saves all three fan curves as edited. Does not apply them."), 1)
        m.addLayout(row)
        self.edmain.hide()

    def button(self, text, slot):
        b = QPushButton(text)
        b.clicked.connect(slot)
        self.buttons.append(b)
        return b

    # -- from the window --------------------------------------------------------------------------
    def set_status(self, s):
        """One status poll (core.status()): saved curves, the active profile and the presets."""
        stored = s["stored_curves"]
        p = s["cpu"].get("platform_profile")
        self.active_prof = p if p in core.PROFILES else None
        self.fill_presets(s)
        if not stored:
            self.model.stored = None
            self.edmsg.setText("Could not read or parse /etc/asusd/fan_curves.ron, so the editor is unavailable.")
            self.edmain.hide()
            return
        self.edmsg.setText("")
        self.edmain.show()
        if not self.built:
            self.built = True
            self.model.stored = stored
            self.model.load(self.active_prof or "performance")
            self.prof_combo.setCurrentIndex(self.prof_combo.findData(self.model.profile))
            self.full_redraw()
        else:
            for f in self.model.set_stored(stored):
                self.redraw(f)
        for i in range(self.prof_combo.count()):
            n = self.prof_combo.itemData(i)
            self.prof_combo.setItemText(i, n + (" (active)" if n == self.active_prof else ""))
        self.refresh_editor()

    def set_busy(self, busy):
        self.busy = busy
        for b in self.buttons:
            b.setEnabled(not busy)
        if not busy:
            self.update_delete()
            self.refresh_locks()

    def applied(self, fans):
        """The window ran these fans' Apply for real and it succeeded."""
        self.model.applied(fans)
        self.refresh_editor()

    def refresh_locks(self):
        """Disable Apply while the fan service or a calibration run owns the edited profile."""
        reason = self.lock(self.model.profile) if self.model.profile else None
        for b in [*self.apply_btns.values(), self.apply_all]:
            b.setEnabled(not self.busy and reason is None)
            b.setToolTip(reason or "")
        self.curve_lock.setText(reason or "")
        self.curve_lock.setVisible(reason is not None)

    # -- drawing ----------------------------------------------------------------------------------
    def redraw(self, f):
        self.charts[f].set_points(self.model.ed[f])
        for i, p in enumerate(self.model.ed[f]):
            a, b = self.spins[f][i]
            for sp, val in ((a, p[0]), (b, p[1])):
                if sp.value() != val:
                    sp.blockSignals(True)
                    sp.setValue(val)
                    sp.blockSignals(False)

    def full_redraw(self):
        for f, _ in FAN_LABELS:
            self.redraw(f)
        self.refresh_editor()

    def refresh_editor(self):
        model = self.model
        if not self.built or not model.stored:
            self.refresh_locks()
            return
        anyd = False
        for f, _ in FAN_LABELS:
            d = model.is_dirty(f)
            anyd = anyd or d
            self.dirty_lbl[f].setVisible(d)
            self.apply_btns[f].setText("Apply to " + model.profile)
            self.en_lbl[f].setText("saved curve " + ("enabled" if model.stored[model.profile][f]["enabled"] else "disabled"))
        self.eddirty.setVisible(anyd)
        msgs = model.warnings(self.active_prof) + list(self.notes(model.profile))
        for i, l in enumerate(self.warn_labels):
            l.setText(msgs[i] if i < len(msgs) else "")
            l.setVisible(i < len(msgs))
        self.edact.setText("Active profile: " + ("n/a" if self.active_prof is None else self.active_prof))
        self.refresh_locks()

    def fill_presets(self, s):
        sig = (tuple(s.get("preset_curves", {})), tuple(s.get("custom_presets", {})))
        self.preset_data = {"builtin": s.get("preset_curves", {}), "custom": s.get("custom_presets", {})}
        if sig != self.preset_sig:
            self.preset_sig = sig
            old = self.psel.currentData()
            self.psel.blockSignals(True)
            self.psel.clear()
            for k in self.preset_data["builtin"]:
                self.psel.addItem("Built-in: " + k, "b:" + k)
            for k in self.preset_data["custom"]:
                self.psel.addItem("Custom: " + k, "c:" + k)
            idx = self.psel.findData(old)
            self.psel.setCurrentIndex(idx if idx >= 0 else 0)
            self.psel.blockSignals(False)
        self.update_delete()

    def update_delete(self):
        if not self.busy:
            self.pdel.setEnabled(str(self.psel.currentData() or "").startswith("c:"))

    # -- events -----------------------------------------------------------------------------------
    def confirm(self, title, text):
        return QMessageBox.question(self, title, text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes

    def on_drag(self, f, i, t, v):
        if not self.model.ed:
            return
        self.model.set_point(f, i, t, v)
        self.redraw(f)
        self.refresh_editor()

    def on_spin(self, f, i, kind, value):
        if not self.model.ed:
            return
        p = self.model.ed[f][i]
        if kind == "t":
            self.model.set_point(f, i, value, p[1])
        else:
            self.model.set_point(f, i, p[0], value)
        self.redraw(f)          # also shows the clamped value
        self.refresh_editor()

    def on_profile_chosen(self, idx):
        new = self.prof_combo.itemData(idx)
        if new == self.model.profile:
            return
        if self.model.any_dirty() and not self.confirm("Fan curves", "Discard unsaved edits and switch profile?"):
            self.prof_combo.setCurrentIndex(self.prof_combo.findData(self.model.profile))
            return
        self.model.load(new)
        self.full_redraw()

    def on_reload(self):
        if not self.model.stored:
            return
        self.model.load()
        self.full_redraw()
        self.message.emit("Edits discarded; showing saved curves for %s." % self.model.profile)

    def check_send(self, f):
        try:
            core.validate_points(self.model.send_pts(f), f)
            return True
        except ValueError as e:
            self.message.emit("Error: " + str(e))
            return False

    def apply_fans(self, fans):
        if not self.model.ed or not all(self.check_send(f) for f in fans):
            return
        profile = self.model.profile
        self.applyRequested.emit([("fan-curve", {"profile": profile, "fan": f, "points": self.model.send_pts(f)},
                                   "%s -> %s" % (f, profile)) for f in fans])

    def on_preset_load(self):
        v = self.psel.currentData()
        if not v or not self.model.ed:
            return
        k = v[2:]
        src = (self.preset_data["custom"] if v[0] == "c" else self.preset_data["builtin"]).get(k)
        if not src:
            return
        try:
            curves = core.validate_curves({f: [list(p) for p in src.get(f, ())] for f in core.FANS})
        except (ValueError, AttributeError) as e:
            self.message.emit("Error: preset '%s' is not usable (%s)." % (k, e))
            return
        self.model.load_curves(curves)
        self.full_redraw()
        self.message.emit("Loaded preset '%s' into the editor. Nothing was applied." % k)

    def on_preset_delete(self):
        v = self.psel.currentData()
        if not v or not str(v).startswith("c:"):
            return
        if self.confirm("Delete preset", "Delete custom preset '%s'?" % v[2:]):
            self.applyRequested.emit([("delete-preset", {"name": v[2:]}, None)])

    def on_preset_save(self):
        if not self.model.ed:
            return
        n = self.pname.text().strip()
        if not core.NAME_RE.fullmatch(n):
            self.message.emit("Error: preset name must be 1-32 characters: letters, digits, space, dash, underscore.")
            return
        if not all(self.check_send(f) for f, _ in FAN_LABELS):
            return
        self.applyRequested.emit([("save-preset", {"name": n, "curves": {f: self.model.send_pts(f) for f, _ in FAN_LABELS}}, None)])
