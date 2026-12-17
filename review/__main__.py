"""Linux desktop entry point."""

import argparse
from io import BytesIO
from pathlib import Path
import sqlite3

import cairo

from .gtk import Gtk, GLib, Gdk, background
from .voice import VoiceBar
from . import ipc, live_board, notifications
from .connection import Connection
from .watch import ProjectWatch

from .canvas import Canvas
from .controls import DisplayControls, Navigator, JumpList, JobList, ChangeLinks
from .jobs import WRITE_STATES, JobQueue, State, revalidate
from .history import History, fingerprint
from .navigation import locate
from .project import Project, blocking_locks, scan
from . import drawing, comparison, restoration


def button(label, action):
    b = Gtk.Button(label=label)
    b.connect("clicked", action)
    return b


def text_box(container, height, editable):
    area = Gtk.TextView(
        wrap_mode=Gtk.WrapMode.WORD_CHAR,
        editable=editable,
        left_margin=10,
        right_margin=10,
        top_margin=8,
        bottom_margin=8,
    )
    scroller = Gtk.ScrolledWindow()
    scroller.set_min_content_height(height)
    scroller.set_shadow_type(Gtk.ShadowType.IN)
    scroller.add(area)
    container.pack_start(scroller, not editable, True, 0)
    return area


class Review(Gtk.Window):
    def __init__(self, path):
        super().__init__(title="KiCad Review")
        self.set_default_size(1250, 790)
        self.connect(
            "destroy", lambda *_: Gtk.main_quit() if Gtk.main_level() else None
        )
        self.connect("delete-event", self.closing)
        self.connect("focus-in-event", lambda *_: self.set_urgency_hint(False))
        self.queue = JobQueue()
        self.history = None
        self.draft_timer = None
        self.connect("destroy", self.close_history)
        self.current = None
        self.browsing_archive = False
        self.last_active = None
        self.last_archived = None
        self.connection = None
        self.refreshing = False
        self.refresh_error = ""
        self.writing = False
        self.revert_task = self.revert_preview = None
        self.revert_locks = ()
        self.timer = None
        self.syncing = False
        self.reply_to = None
        self.busy = False
        self.source = None
        self.pages = {}
        self.choosing = False
        self.canvas = Canvas(self.selection, self.open_page)
        self.choose = Gtk.ComboBoxText()
        self.choose.connect("changed", self.switch)
        self.compare = Gtk.ComboBoxText()
        for title in ("原本", "変更案", "差分を重ねる"):
            self.compare.append_text(title)
        self.compare.set_active(0)
        self.compare.connect("changed", self.switch)
        self.inspect = button("ERC / DRC", self.inspect_source)
        self.open = button("開く", self.pick)
        self.reload = button("再読込", lambda *_: self.read(self.path))
        self.undo = button("一筆戻す", self.canvas.undo)
        header = Gtk.HeaderBar(title="KiCad Review", show_close_button=True)
        self.set_titlebar(header)
        for b in (self.open, self.reload, self.choose):
            header.pack_start(b)
        for b in (
            self.compare,
            self.inspect,
            self.undo,
            button("全体", self.canvas.fit),
        ):
            header.pack_end(b)
        body = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.add(body)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        body.pack_start(left, True, True, 0)
        self.options = DisplayControls(self.canvas, self.navigate)
        left.pack_start(self.options, False, False, 0)
        self.workspace = Gtk.Paned(
            orientation=Gtk.Orientation.HORIZONTAL, wide_handle=True
        )
        self.workspace.pack1(self.options.dock, False, False)
        self.canvas.set_size_request(240, 160)
        self.workspace.pack2(self.canvas, True, False)
        self.workspace.set_position(230)
        left.pack_start(self.workspace, True, True, 0)
        self.hint = Gtk.Label(margin=7)
        left.pack_start(self.hint, False, False, 0)
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, name="codex")
        body.pack_end(sidebar, False, False, 0)
        css = Gtk.CssProvider()
        css.load_from_path(str(Path(__file__).with_name("panel.css")))
        Gtk.StyleContext.add_provider_for_screen(
            self.get_screen(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=14)
        panel.set_size_request(352, -1)
        sidebar.pack_start(panel, True, True, 0)
        self.mode = Gtk.ComboBoxText()
        self.mode.append_text("確認して反映（既定）")
        self.mode.append_text("自動反映（確認なし）")
        self.mode.set_active(0)
        self.navigator = Navigator(self.navigate)
        self.connect("key-press-event", self.shortcut)
        panel.add(self.navigator)
        settings = Gtk.Box(spacing=6)
        settings.pack_start(self.mode, True, True, 0)
        self.count = Gtk.ComboBoxText()
        self.count.append_text("1案")
        self.count.append_text("2案を比較")
        self.count.set_active(0)
        self.mode.connect("changed", self.mode_changed)
        settings.add(self.count)
        target = Gtk.Box(spacing=5)
        self.target = Gtk.Label(
            xalign=0, ellipsize=3, max_width_chars=12, name="target"
        )
        target.pack_start(self.target, True, True, 0)
        self.indicator = button("KiCad", lambda *_: self.watch.refresh())
        self.indicator.set_name("connection")
        self.indicator.set_size_request(116, -1)
        target.pack_start(self.indicator, False, False, 0)
        self.sync = button("選択を取得", self.pull_selection)
        self.sync.set_tooltip_text("KiCad の基板エディターで選択中の要素に移動")
        target.add(self.sync)
        panel.add(target)
        heading = Gtk.Box(spacing=8, margin_top=3)
        self.heading = Gtk.Label(label="Codex", name="heading")
        heading.add(self.heading)
        self.activity = Gtk.Label(name="activity", ellipsize=3)
        heading.pack_start(self.activity, True, True, 0)
        self.archives = button("保管済み", self.toggle_archive)
        self.archives.set_name("archives")
        heading.pack_end(self.archives, False, False, 0)
        self.bell = Gtk.ToggleButton(name="notifications", active=True)
        self.bell.set_always_show_image(True)
        self.bell.connect("toggled", self.notification_settings)
        self.notification_settings()
        heading.pack_end(self.bell, False, False, 0)
        panel.add(heading)
        self.requests = JobList(self.select_job)
        panel.add(self.requests)
        self.warning = Gtk.Label(
            xalign=0, wrap=True, max_width_chars=34, no_show_all=True
        )
        panel.add(self.warning)
        self.status = Gtk.Label(
            xalign=0, ellipsize=3, max_width_chars=18, selectable=True, name="status"
        )
        self.status.connect(
            "notify::label", lambda w, _: w.set_tooltip_text(w.get_text())
        )
        details = Gtk.Box(spacing=4)
        details.pack_start(self.status, True, True, 0)
        self.snapshot = button("送信画像", self.view_snapshot)
        self.snapshot.set_tooltip_text("この依頼に添付した手描き入りの画像を表示")
        details.add(self.snapshot)
        self.archive = button("アーカイブ", self.archive_thread)
        details.add(self.archive)
        panel.add(details)
        self.choices = Gtk.Box(spacing=5, homogeneous=True)
        panel.add(self.choices)
        self.tabs = Gtk.Notebook()
        panel.pack_start(self.tabs, True, True, 0)
        proposal = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.save_target = Gtk.Label(
            name="save-target",
            xalign=0,
            ellipsize=3,
            max_width_chars=32,
            no_show_all=True,
        )
        proposal.add(self.save_target)
        self.lock_notice = Gtk.Label(
            name="lock-notice",
            wrap=True,
            xalign=0,
            max_width_chars=32,
            no_show_all=True,
        )
        proposal.add(self.lock_notice)
        log = text_box(proposal, 105, False)
        self.links = ChangeLinks(log, self.jump_change)
        self.log = log.get_buffer()
        self.log.create_tag("muted", foreground="#c6c5c9", scale=0.93)
        self.log.create_tag("title", foreground="#bbcbff", weight=700)
        self.log.create_tag("alert", foreground="#ff9baf", weight=700)
        self.issues = JumpList(self.jump)
        self.tabs.append_page(proposal, Gtk.Label(label="提案"))
        self.tabs.append_page(self.issues, Gtk.Label(label="検査"))
        self.reset_tabs()
        self.actions = Gtk.Box(spacing=6, homogeneous=True)
        self.apply = button("保存して確定", lambda *_: self.publish(False))
        self.apply.set_name("apply")
        self.apply_in_editor = button(
            "KiCad に反映", lambda *_: self.publish(False, editor=True)
        )
        self.apply_in_editor.set_name("apply")
        self.apply_in_editor.set_tooltip_text(
            "選択した案を起動中の基板エディターに送って保存します。KiCad でまとめて元に戻せます。"
        )
        self.reject = button("破棄", self.discard)
        self.reply = button("返信", self.begin_reply)
        self.reply.set_name("reply")
        self.revert = button("元に戻す…", self.prepare_revert)
        self.cancel_revert = button("キャンセル", lambda *_: self.show_job())
        self.confirm_revert = button("元に戻して保存", self.save_revert)
        self.confirm_revert.set_name("apply")
        for action in (
            self.reject,
            self.reply,
            self.apply,
            self.apply_in_editor,
            self.revert,
            self.cancel_revert,
            self.confirm_revert,
        ):
            self.actions.add(action)
        panel.add(self.actions)
        self.archive_actions = Gtk.Box(spacing=6, homogeneous=True)
        self.restore = button("スレッドを復元", self.restore_thread)
        self.delete = button("完全に削除…", self.delete_thread)
        self.delete.set_name("delete-thread")
        self.archive_actions.add(self.restore)
        self.archive_actions.add(self.delete)
        panel.add(self.archive_actions)
        panel.add(settings)
        composer = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, name="composer", spacing=4
        )
        panel.add(composer)
        editor = Gtk.Box(spacing=5, margin_start=10, margin_end=8, margin_top=6)
        self.destination = Gtk.Label(
            label="新しい指示",
            xalign=0,
            name="destination",
            ellipsize=3,
            max_width_chars=16,
        )
        editor.pack_start(self.destination, True, True, 0)
        self.cancel_reply = button("×", self.end_reply)
        self.cancel_reply.set_name("cancel-reply")
        self.cancel_reply.set_no_show_all(True)
        self.cancel_reply.set_tooltip_text("返信を解除して新しい指示に戻す")
        editor.add(self.cancel_reply)
        editor.pack_end(
            Gtk.Label(label="Enter 送信   Ctrl+Enter 改行", name="keys"),
            False,
            False,
            0,
        )
        composer.add(editor)
        self.prompt_view = text_box(composer, 68, True)
        self.prompt_view.connect(
            "focus-in-event",
            lambda *_: composer.get_style_context().add_class("focused"),
        )
        self.prompt_view.connect(
            "focus-out-event",
            lambda *_: composer.get_style_context().remove_class("focused"),
        )
        self.prompt = self.prompt_view.get_buffer()
        self.prompt.connect("changed", self.draft_changed)
        self.prompt_view.connect("key-press-event", self.prompt_key)
        self.voice = VoiceBar(
            self.prompt_view, self.controls, self.status, lambda: self.canvas.selected
        )
        self.voice.set_margin_bottom(7)
        self.voice.set_margin_start(7)
        self.voice.set_margin_end(7)
        self.send = button("送信", self.submit)
        self.send.set_name("send")
        self.send.set_image(
            Gtk.Image.new_from_icon_name("go-up-symbolic", Gtk.IconSize.BUTTON)
        )
        self.send.set_always_show_image(True)
        self.send.set_tooltip_text("指示・原本の表示画像・設計コピーを Codex に送る")
        self.voice.pack_end(self.send, False, False, 0)
        composer.add(self.voice)
        self.watch = ProjectWatch(
            lambda: self.busy or self.writing or self.queue.requires_reload,
            self.observe_files,
            self.show_connection,
        )
        self.show_all()
        self.controls()
        if path:
            self.read(path)
        else:
            self.status.set_text("KiCad ファイルを開いてください")

    def mode_changed(self, *_):
        if self.mode.get_active() == 1:
            self.count.set_active(0)
        self.controls()

    def notification_settings(self, *_):
        enabled = self.bell.get_active()
        icon = (
            "preferences-system-notifications" if enabled else "notifications-disabled"
        )
        self.bell.set_image(
            Gtk.Image.new_from_icon_name(f"{icon}-symbolic", Gtk.IconSize.MENU)
        )
        state = "オン" if enabled else "オフ"
        self.bell.set_tooltip_text(
            f"作業完了のデスクトップ通知　{state}（設計ごとに記憶）"
        )
        self.bell.get_accessible().set_name(f"作業完了通知　{state}")
        self.draft_changed()

    def notify_completion(self, job):
        body = notifications.message(job)
        if not body or job.archived or not self.bell.get_active():
            return
        queue = self.queue

        def done(_, error):
            if (
                self.history
                and self.queue is queue
                and self.bell.get_active()
                and error
            ):
                self.bell.set_tooltip_text(
                    "通知を送れませんでした。notify-send とデスクトップの通知設定を確認してください。"
                )
                if not self.is_active():
                    self.set_urgency_hint(True)

        background(lambda: notifications.send(job.number, body), done)

    def reset_tabs(self):
        self.issues.fill([], "上の「ERC / DRC」で保存版を検査できます。")
        self.tabs.set_current_page(0)

    @property
    def option(self):
        return self.revert_preview or (self.current.option if self.current else None)

    def closing(self, *_):
        if self.busy or self.queue.working or self.syncing or self.voice.recording:
            self.status.set_text("処理の完了後に閉じられます")
            return True
        if not self.can_leave_project():
            return True
        self.history = None
        return False

    def controls(self):
        ready = not self.busy
        available = ready and not self.voice.recording and not self.syncing
        idle = available and not self.queue.working
        self.indicator.set_visible(self.source is not None)
        self.indicator.set_sensitive(ready and not self.writing)
        self.bell.set_sensitive(ready and bool(self.history))
        self.sync.set_sensitive(
            ready and not self.syncing and not self.writing and "基板" in self.pages
        )
        self.voice.set_sensitive(ready and bool(self.source))
        running = sum(j.state == State.RUNNING for j in self.queue.jobs)
        waiting = sum(j.state == State.QUEUED for j in self.queue.jobs)
        review_count = sum(
            not j.archived and j.state in (State.REVIEW, State.SAVED)
            for j in self.queue.jobs
        )
        self.activity.set_text(
            f"実行中 {running}　待機 {waiting}　確認待ち {review_count}"
        )
        self.thread_controls()
        self.open.set_sensitive(idle)
        self.reload.set_sensitive(idle and bool(self.source))
        self.mode.set_sensitive(ready)
        self.count.set_sensitive(ready and self.mode.get_active() == 0)
        self.prompt_view.set_sensitive(ready and bool(self.source))
        self.cancel_reply.set_sensitive(ready)
        self.send.set_sensitive(
            available
            and bool(self.history)
            and not self.writing
            and not self.refreshing
            and not self.queue.requires_reload
        )
        self.requests.set_sensitive(ready)
        self.snapshot.set_visible(self.current is not None)
        self.snapshot.set_sensitive(ready)
        self.requests.set_visible(bool(self.requests.by_number))
        self.actions.set_visible(
            bool(self.current)
            and not self.current.archived
            and self.current.state not in (State.RUNNING, State.READY, *WRITE_STATES)
        )
        self.choices.set_visible(bool(self.current and self.current.option))
        preview = self.revert_preview is not None
        reverting = preview or self.revert_task is not None
        saved = self.current and self.current.state in (State.APPLIED, State.REVERTED)
        reapply = self.current and self.current.reapplying
        self.revert.set_label("再反映…" if reapply else "元に戻す…")
        self.revert.set_tooltip_text(
            "取り消した変更を再反映する前に差分を確認します。"
            if reapply
            else "この依頼で保存した変更を取り消す差分を確認します。"
        )
        self.confirm_revert.set_label("再反映して保存" if reapply else "元に戻して保存")
        self.revert.set_visible(
            bool(saved and self.current.undo_record and not reverting)
        )
        self.revert.set_sensitive(
            available
            and not self.writing
            and not self.refreshing
            and not self.queue.requires_reload
        )
        self.cancel_revert.set_visible(reverting)
        self.cancel_revert.set_sensitive(ready and not self.writing)
        self.confirm_revert.set_visible(preview)
        self.reply.set_visible(not reverting)
        self.reject.set_visible(not saved)
        retry = self.current and not self.can_reply()
        if self.current and self.current.state == State.SAVED:
            self.reply.set_label("再検査")
        else:
            self.reply.set_label("再依頼" if retry else "返信")
        self.reply.set_sensitive(
            ready
            and bool(self.current)
            and not self.current.archived
            and not self.current.working
        )
        pending = self.option is not None
        self.compare.set_visible(pending)
        self.compare.set_sensitive(ready and pending)
        self.inspect.set_sensitive(
            idle and bool(self.source) and not pending and not self.refreshing
        )
        self.tabs.set_sensitive(ready)
        self.choices.set_sensitive(ready and not self.writing)
        review = pending and self.current.state == State.REVIEW
        queued = self.current and self.current.state == State.QUEUED
        allowed = (
            (review or preview)
            and not self.option.candidate.blocked
            and not self.queue.requires_reload
        )
        locks = (
            (self.revert_locks if preview else self.current.target_locks)
            if allowed
            else ()
        )
        self.confirm_revert.set_sensitive(
            preview
            and allowed
            and not locks
            and available
            and not self.writing
            and not self.refreshing
        )
        editor = bool(review and self.current.editor_target)
        self.save_target.set_visible(allowed and not locks)
        self.apply.set_visible(review and not editor)
        self.apply_in_editor.set_visible(editor)
        self.apply_in_editor.set_sensitive(
            editor
            and ready
            and not self.writing
            and not self.syncing
            and not self.refreshing
        )
        self.lock_notice.set_name("editor-notice" if editor else "lock-notice")
        self.lock_notice.set_visible(bool(locks) or self.queue.requires_reload)
        if self.queue.requires_reload:
            self.lock_notice.set_text(
                "KiCad 側の状態を確認し、保存後に「再読込」してください。"
            )
            self.lock_notice.set_tooltip_text(None)
        elif editor:
            name = str(self.option.candidate.changed[0])
            short = name if len(name) <= 30 else "…" + name[-29:]
            hint = {
                Connection.SAVED: f"{self.option.title[0]}案を反映・保存",
                Connection.UNSAVED: "先に KiCad で保存してください。",
                Connection.OTHER: "KiCad で同じ基板を開いてください。",
                Connection.OFFLINE: "基板がロック中です。解除後に直接保存できます。",
                Connection.NO_EDITOR: "KiCad で対象の基板を開いてください。",
                Connection.BUSY: "KiCad の応答を待っています。",
                Connection.AMBIGUOUS: "同じ基板を開くエディターを一つに絞ってください。",
                Connection.ERROR: "右上の KiCad 表示で詳細を確認してください。",
            }.get(self.connection, "反映前に保存版との一致を確認します。")
            self.lock_notice.set_text(f"{short}　{hint}")
            self.lock_notice.set_tooltip_text(name)
        elif locks:
            name = str(locks[0])
            short = name if len(name) <= 30 else "…" + name[-29:]
            others = f" ほか {len(locks) - 1} 件" if len(locks) > 1 else ""
            action = self.confirm_revert if preview else self.apply
            self.lock_notice.set_text(
                f"KiCad で {short}{others} を保存して閉じてください。"
                f"ロック解除後に「{action.get_label()}」を押せます。"
            )
            self.lock_notice.set_tooltip_text("\n".join(map(str, locks)))
        self.apply.set_sensitive(
            ready
            and not self.writing
            and not self.refreshing
            and review
            and allowed
            and not locks
        )
        self.reject.set_sensitive(
            ready
            and bool(
                review or queued or (self.current and self.current.state == State.SAVED)
            )
        )
        self.choose.set_sensitive(ready)
        self.canvas.set_sensitive(ready)
        self.options.set_sensitive(ready and bool(self.pages))
        self.options.dock.set_sensitive(ready)
        self.navigator.set_sensitive(ready and bool(self.pages))
        self.undo.set_sensitive(
            ready and bool(self.pages) and bool(self.canvas.view.strokes)
        )

    def task(self, message, work, done):
        self.busy = True
        self.status.set_text(message)
        self.controls()

        def finish(value, error):
            self.busy = False
            if error:
                self.status.set_text(str(error)[:350])
            else:
                done(value)
            self.controls()
            return False

        background(work, finish)

    def pick(self, *_):
        dialog = Gtk.FileChooserNative.new(
            "設計を開く", self, Gtk.FileChooserAction.OPEN, "開く", "取消"
        )
        f = Gtk.FileFilter()
        f.set_name("KiCad")
        for pattern in ("*.kicad_sch", "*.kicad_pcb", "*.kicad_pro"):
            f.add_pattern(pattern)
        dialog.add_filter(f)
        if dialog.run() == Gtk.ResponseType.ACCEPT:
            self.read(Path(dialog.get_filename()))
        dialog.destroy()

    def history_warning(self, error):
        self.warning.set_text(f"履歴を保存できません。{str(error)[:180]}")
        self.warning.show()

    def persist(self, session=None):
        if not self.history:
            return True
        try:
            self.history.save(self.queue.jobs, session)
        except (OSError, sqlite3.Error) as exc:
            self.history_warning(exc)
            return False
        if session is not None:
            self.warning.hide()
        return True

    def draft_changed(self, *_):
        if self.history and not self.busy:
            if self.draft_timer:
                GLib.source_remove(self.draft_timer)
            self.draft_timer = GLib.timeout_add(450, self.save_draft)

    def save_draft(self):
        self.draft_timer = None
        self.flush_draft()
        return False

    def flush_draft(self):
        if self.draft_timer:
            GLib.source_remove(self.draft_timer)
            self.draft_timer = None
        if not self.history:
            return True
        reply = self.reply_to
        if reply and reply["revision"] != self.queue.revision:
            reply = None
        w, h = self.canvas.get_allocated_width(), self.canvas.get_allocated_height()
        return self.persist(
            {
                "source": self.source_id,
                "notifications": self.bell.get_active(),
                "selected": self.last_active,
                "page": self.choose.get_active_text(),
                "text": self.prompt.get_text(*self.prompt.get_bounds(), False),
                "reply_to": reply,
                "views": {
                    name: view.snapshot(w, h)
                    for name, view in self.canvas.views.items()
                },
            }
        )

    def can_leave_project(self):
        if self.flush_draft():
            return True
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            text="履歴と下書きの最新の変更を保存できませんでした",
        )
        dialog.format_secondary_text("このまま続けると未保存の変更が失われます。")
        dialog.add_button("戻る", Gtk.ResponseType.CANCEL)
        dialog.add_button("保存せずに続ける", Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        proceed = dialog.run() == Gtk.ResponseType.ACCEPT
        dialog.destroy()
        return proceed

    def close_history(self, *_):
        self.revert_task = None
        self.watch.close()
        self.flush_draft()
        self.history = None
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = None

    def view_snapshot(self, *_):
        job = self.current
        try:
            data = self.history.image(job.number)
            surface = cairo.ImageSurface.create_from_png(BytesIO(data))
        except (OSError, sqlite3.Error, cairo.Error, TypeError) as exc:
            self.status.set_text(f"送信画像を読み込めません　{exc}")
            return
        window = Gtk.Window(
            title=f"#{job.number}　{job.request['page']}　{job.created[:16].replace('T', ' ')}",
            transient_for=self,
            destroy_with_parent=True,
        )
        window.set_default_size(
            min(950, surface.get_width()), min(680, surface.get_height())
        )
        scroller = Gtk.ScrolledWindow()
        scroller.add(Gtk.Image.new_from_surface(surface))
        window.add(scroller)
        window.show_all()

    def thread_controls(self):
        archived = sum(
            j.archived and j.number == j.root_number for j in self.queue.jobs
        )
        browsing = self.browsing_archive
        self.heading.set_text("保管済み" if browsing else "Codex")
        self.archives.set_label("一覧に戻る" if browsing else f"保管済み {archived}")
        self.archives.set_visible(bool(archived) or browsing)
        self.archives.set_sensitive(not self.busy)
        self.archive_actions.set_visible(browsing and bool(self.current))
        self.archive_actions.set_sensitive(not self.busy)
        self.archive.set_visible(not browsing and bool(self.current))
        if not self.current:
            return
        thread = self.queue.thread(self.current)
        working = any(j.working for j in thread)
        self.archive.set_sensitive(not self.busy and not working)
        self.archive.set_tooltip_text(
            "スレッド内の処理が終わるとアーカイブできます"
            if working
            else f"#{self.current.root_number} とすべての返信（計 {len(thread)} 件）を保管済みに移動"
        )

    def list_threads(self, archived, selected=None):
        self.revert_task = self.revert_preview = None
        self.browsing_archive = archived
        self.current = None
        self.clear_choices()
        self.compare.set_active(0)
        visible = [job for job in self.queue.jobs if job.archived == archived]
        self.requests.reset(visible, selected)
        if not visible:
            self.last_active = None
            self.reset_tabs()
            self.status.set_text("保存版を表示中")
            self.log.set_text(
                "依頼はすべて保管済みです。「保管済み」から復元できます。"
                if self.queue.jobs
                else "図面に手描きで印をつけ、下の欄に指示を入力してください。\n\n送信時には、表示画像と回路図・基板・子シート・設定ファイルのコピーを Codex に渡します。"
            )
        self.requests.update_times(self.queue)
        self.controls()

    def toggle_archive(self, *_):
        if self.browsing_archive:
            self.list_threads(False, self.last_active)
        else:
            self.list_threads(True, self.last_archived)

    def archive_thread(self, *_):
        self.change_thread(True)

    def restore_thread(self, *_):
        self.change_thread(False)

    def delete_thread(self, *_):
        job = self.current
        if not job or not job.archived:
            return
        thread = self.queue.thread(job)
        title = " ".join(thread[0].request["instruction"].split())
        dialog = Gtk.MessageDialog(
            transient_for=self,
            modal=True,
            message_type=Gtk.MessageType.WARNING,
            text=f"スレッド #{job.root_number} を完全に削除しますか？",
        )
        dialog.format_secondary_text(
            f"「{title[:56]}{'…' if len(title) > 56 else ''}」\n\n"
            f"依頼と返信の計 {len(thread)} 件、回答、送信画像、変更案を履歴から削除します。"
            "元に戻せません。設計ファイルとバックアップは残ります。"
        )
        dialog.add_button("キャンセル", Gtk.ResponseType.CANCEL)
        dialog.add_button("完全に削除", Gtk.ResponseType.ACCEPT)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        confirmed = dialog.run() == Gtk.ResponseType.ACCEPT
        dialog.destroy()
        if confirmed and self.current is job:
            self.change_thread(None)

    def change_thread(self, archived):
        job = self.current
        if not job or self.busy or not self.history:
            return
        thread = self.queue.thread(job)
        if any(j.working for j in thread) or not self.flush_draft():
            return
        try:
            if archived is None:
                self.history.delete_thread(thread)
                self.queue.jobs = [
                    j for j in self.queue.jobs if j.root_number != job.root_number
                ]
            else:
                self.history.set_archived(thread, archived)
        except (OSError, sqlite3.Error) as exc:
            self.history_warning(exc)
            return
        if archived:
            self.last_archived = job.number
            for member in thread:
                member.suspend_preview()
            if self.reply_to and any(
                j.number == self.reply_to["number"] for j in thread
            ):
                self.end_reply()
            self.list_threads(False)
        elif archived is False:
            self.list_threads(False, job.number)
        elif any(j.archived for j in self.queue.jobs):
            self.list_threads(True)
        else:
            self.list_threads(False, self.last_active)
        self.draft_changed()

    def read(self, path):
        if not self.can_leave_project():
            return

        def work():
            source = Project.read(path)
            pages = drawing.load(source)
            source_id = fingerprint(source)
            try:
                history = History(source)
                queue, draft = history.load(source_id, project=source)
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                return source, pages, source_id, None, JobQueue(), {}, str(exc)
            return source, pages, source_id, history, queue, draft, None

        def done(result):
            self.history = None
            self.current = None
            self.choose.remove_all()
            (
                self.source,
                self.pages,
                self.source_id,
                history,
                self.queue,
                draft,
                error,
            ) = result
            self.end_reply()
            self.clear_choices()
            self.compare.set_active(0)
            self.voice.references = {
                o.ref for page in self.pages.values() for o in page.items if o.ref
            }
            self.path = path
            self.bell.set_active(draft.get("notifications", True))
            self.refreshing = False
            self.refresh_error = ""
            self.get_titlebar().set_title(self.source.stem)
            self.mode.set_active(0)
            self.count.set_active(0)
            self.reset_tabs()
            self.prompt.set_text(draft.get("text", ""))
            if reply := draft.get("reply_to"):
                self.set_reply(reply)
            self.navigator.entry.set_text("")
            self.canvas.views.clear()
            self.canvas.selected = []
            for name in self.pages:
                self.choose.append_text(name)
            w, h = self.canvas.get_allocated_width(), self.canvas.get_allocated_height()
            for name, data in draft.get("views", {}).items():
                if name in self.pages:
                    self.canvas.views[name] = drawing.View.restore(data, w, h)
            page = draft.get("page")
            if page not in self.pages:
                page = "基板" if path.suffix == ".kicad_pcb" else next(iter(self.pages))
            self.open_page(page)
            self.status.set_text("保存版を表示中")
            self.history = history
            self.warning.hide()
            if error:
                self.warning.set_text(
                    f"履歴を開けないため送信できません。{error[:180]}"
                )
                self.warning.show()
            self.last_archived = None
            self.list_threads(False, draft.get("selected"))
            self.show_connection(None)
            self.watch.start(self.source, path, self.pages)

        self.task("保存した図面を読み込み中…", work, done)

    def open_page(self, name):
        if not self.busy and name in self.pages:
            self.choose.set_active(list(self.pages).index(name))

    def displayed_pages(self):
        if not self.option or self.compare.get_active() == 0:
            return self.pages
        return (
            self.option.overlays
            if self.compare.get_active() == 2
            else self.option.pages
        )

    def switch(self, *_):
        name = self.choose.get_active_text()
        if name:
            self.hint.set_text(
                "緑 ＋ 追加　　赤 − 削除　　矢印 移動　　破線 属性変更"
                if self.compare.get_active() == 2
                else "左ドラッグで手描き　・　中 / 右で移動　・　Shift ＋ 左で範囲選択"
            )
            self.canvas.show_page(name, self.displayed_pages()[name])
            self.options.sync()
            if not any(
                w.is_focus()
                for w in (self.prompt_view, self.navigator.entry, self.requests.table)
            ):
                self.canvas.grab_focus()
            self.controls()

    def shortcut(self, widget, event):
        if event.state & Gdk.ModifierType.CONTROL_MASK and event.keyval == Gdk.KEY_f:
            self.navigator.entry.grab_focus()
            self.navigator.entry.select_region(0, -1)
            return True
        return False

    def navigate(self, target):
        if self.busy:
            return
        pages = self.displayed_pages()
        if target.page not in pages:
            return
        self.open_page(target.page)
        c = self.canvas
        if locate(
            c.page, c.view, target, c.get_allocated_width(), c.get_allocated_height()
        ):
            c.markers = ()
            self.options.sync()
            c.refresh_selection()
            c.grab_focus()

    def selection(self):
        region = self.canvas.view.region
        chosen = self.canvas.chosen
        prefix = "選択"
        if region:
            (x, y), (r, b) = region
            prefix = f"範囲 {abs(r - x):.2f} × {abs(b - y):.2f} mm"
        titles = [item.title for item in chosen[:30]]
        self.target.set_text(f"{prefix}　{len(chosen)}件　" + "、".join(titles[:3]))
        if self.canvas.view.net:
            self.target.set_text(
                f"強調　{self.canvas.view.net}　{len(self.canvas.highlighted)}件　"
                + "、".join(titles[:1])
            )
        self.target.set_tooltip_text("\n".join(titles) or None)
        pages = self.displayed_pages()
        self.navigator.update(pages, self.choose.get_active_text(), self.canvas)
        self.draft_changed()
        self.controls()

    def prompt_key(self, widget, event):
        if event.keyval not in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            return False
        # Let the input method consume the key that commits a conversion.
        if widget.im_context_filter_keypress(event):
            return True
        if event.state & Gdk.ModifierType.CONTROL_MASK:
            self.prompt.delete_selection(True, True)
            self.prompt.insert_at_cursor("\n")
        else:
            self.submit()
        return True

    def can_reply(self):
        return self.current.state in (
            State.REVIEW,
            State.ANSWER,
            State.APPLIED,
            State.REVERTED,
        )

    def set_reply(self, context):
        self.reply_to = context
        choice = f" {context['choice'][0]}案" if context.get("choice") else ""
        self.destination.set_text(f"#{context['number']}{choice} に返信")
        self.cancel_reply.show()
        self.send.set_label("返信")
        self.draft_changed()

    def begin_reply(self, *_):
        job = self.current
        if not job or job.archived:
            return
        if job.state == State.SAVED:
            self.select_job(job)
            return
        if self.can_reply():
            self.set_reply(job.reply_context(self.queue.revision))
        else:
            if self.prompt.get_char_count():
                self.status.set_text("再依頼するには、入力中の下書きを空にしてください")
                return
            self.end_reply()
            self.prompt.set_text(job.request["instruction"])
        self.prompt_view.grab_focus()

    def end_reply(self, *_):
        self.reply_to = None
        self.cancel_reply.hide()
        self.destination.set_text("新しい指示")
        self.send.set_label("送信")
        self.draft_changed()

    def strokes(self):
        return {
            name: view.strokes
            for name, view in self.canvas.views.items()
            if view.strokes
        }

    def pull_selection(self, *_):
        source = self.source
        path = source.root / source.main(".kicad_pcb")
        self.syncing = True
        self.status.set_text("KiCad の選択を取得中…")
        self.controls()

        def done(ids, error):
            self.syncing = False
            self.controls()
            if error:
                self.status.set_text(f"KiCad の IPC 接続を確認してください　{error}")
                return
            if source is not self.source:
                self.status.set_text("保存版が変わりました。選択を再取得してください")
                return
            items, ambiguous = ipc.match(self.pages["基板"].items, ids)
            if not items:
                self.status.set_text(
                    "UUID が重複しています。図面上で範囲を指定してください"
                    if ambiguous
                    else "選択された要素が保存版にありません"
                    if ids
                    else "KiCad で基板の要素を選択してください"
                )
                return
            self.compare.set_active(0)
            self.open_page("基板")
            points = ipc.reveal(items, self.canvas.view)
            self.options.sync()
            self.canvas.refresh_selection()
            self.canvas.show_points(points, mark=False)
            self.status.set_text(
                f"KiCad の選択　{len({item.uid for item in items})} / {len(ids)} 件を表示"
                + (f"　重複 {len(ambiguous)} 件を除外" if ambiguous else "")
            )

        background(lambda: ipc.selected_ids(path), done)

    def submit(self, *_):
        if not self.send.get_sensitive():
            return
        if self.reply_to and self.reply_to["revision"] != self.queue.revision:
            self.status.set_text(
                "返信先の原本が変わりました。× で返信を解除し、対象を確認してください"
            )
            return
        instruction = self.prompt.get_text(*self.prompt.get_bounds(), False).strip()
        if not instruction:
            self.status.set_text("指示を入力してください")
            return
        auto = self.mode.get_active() == 1
        multiple = not auto and self.count.get_active() == 1
        if self.option:
            self.compare.set_active(0)
        try:
            image = self.canvas.png()
        except RuntimeError as exc:
            self.status.set_text(f"画像を作成できませんでした　{exc}")
            return
        request = {
            "instruction": instruction,
            "page": self.choose.get_active_text(),
            "selected": self.canvas.selected,
            "highlighted_net": self.canvas.view.net,
            "region_mm": self.canvas.view.region,
            "selection_count": len(self.canvas.chosen),
            "selection_first_200": [
                item.context() for item in self.canvas.chosen[:200]
            ],
            "excluded_kinds": sorted(self.canvas.view.excluded),
            "focused_layer": self.canvas.view.focus_layer,
            "visible_layers": sorted(
                layer
                for layer in self.canvas.page.layers
                if layer not in self.canvas.view.hidden
                or layer == self.canvas.view.focus_layer
            ),
            "show_zone_fills": self.canvas.view.fills,
            "strokes_mm": self.strokes(),
            "nets": {
                name: {
                    ref: page.nets[ref]
                    for ref in self.canvas.selected
                    if ref in page.nets
                }
                for name, page in self.pages.items()
            },
        }

        if self.canvas.page.source_file:
            request["source_file"] = self.canvas.page.source_file
        if self.reply_to:
            request["reply_to"] = self.reply_to

        try:
            job = self.queue.submit(request, image, auto, multiple)
            job.origin = self.source, self.pages
        except ValueError as exc:
            self.status.set_text(str(exc))
            return
        if request["strokes_mm"] and self.reply_to:
            job.request["reply_to"]["target"].pop("strokes_mm", None)
        try:
            self.history.accept(job, self.source_id)
        except (OSError, sqlite3.Error) as exc:
            self.queue.jobs.pop()
            self.history_warning(exc)
            return
        self.end_reply()
        self.prompt.set_text("")
        self.canvas.clear_strokes()
        if self.browsing_archive:
            self.list_threads(False, job.number)
        else:
            self.requests.add_job(job)
        self.schedule()

    def schedule(self):
        if not self.writing:
            for job in self.queue.jobs:
                if job.state == State.READY and not job.archived:
                    self.publish(True, job)
                    break
            else:
                for job in self.queue.startable():
                    self.start_job(job)
        self.requests.update_times(self.queue)
        self.persist()
        if self.timer is None and self.queue.working:
            self.timer = GLib.timeout_add_seconds(1, self.tick)
        self.controls()

    def tick(self):
        if not self.queue.working:
            self.timer = None
            return False
        self.requests.update_times(self.queue)
        return True

    def show_connection(self, state):
        self.connection = state
        style = ""
        if self.queue.requires_reload:
            label, style = "要確認", "notice"
            hint = "KiCad で保存状態を確認し、再読込してください。"
        elif self.refresh_error:
            label, style = "同期保留", "notice"
            hint = self.refresh_error
        elif self.refreshing:
            label, style = "同期中", "busy"
            hint = "新しい保存版を読み込んでいます。閲覧や手描きは続けられます。"
        elif state is None:
            label, hint = "確認中", "基板エディターに接続しています。"
        else:
            label, hint = state.value, state.hint
            if self.watch.connection_detail:
                hint += "\n" + self.watch.connection_detail
            if state == Connection.SAVED:
                style = "online"
            elif state == Connection.BUSY:
                style = "busy"
            elif state not in (Connection.OFFLINE, Connection.NO_BOARD):
                style = "notice"
        context = self.indicator.get_style_context()
        for name in ("notice", "online", "busy"):
            if name == style:
                context.add_class(name)
            else:
                context.remove_class(name)
        self.indicator.set_label(f"● KiCad {label}")
        self.indicator.set_tooltip_text(hint + "\nクリックで再確認")
        self.controls()

    def observe_files(self, result, error):
        """Keep the last good view interactive throughout a save or export."""
        previously = self.refreshing
        self.refreshing = bool(error or result.pending)
        self.refresh_error = str(error) if error else ""
        if error:
            self.show_connection(self.connection)
            return
        if result.update:
            fresh, pages, source_id = result.update
            self.queue.invalidate_previous(source_id=source_id)
            self.use_snapshot(fresh, pages, source_id)
            self.schedule()
            return
        if previously != self.refreshing:
            self.show_connection(self.connection)
        if self.revert_preview:
            locks = blocking_locks(result.locks, self.revert_preview.candidate.changed)
            if locks != self.revert_locks:
                self.revert_locks = locks
                self.controls()
        changed = False
        for job in self.queue.jobs:
            if (
                job.state == State.REVIEW
                and not job.archived
                and job.locks != result.locks
            ):
                job.locks = result.locks
                changed = True
                if self.current is job and not job.option.candidate.blocked:
                    self.status.set_text(f"#{job.number}　{job.status}")
        if changed:
            self.requests.update_times(self.queue)
            self.controls()

    def use_snapshot(self, source, pages, source_id):
        # Retain the actual view objects, including an in-progress pen stroke.
        outdated_revert = (
            (self.revert_preview or self.revert_task)
            and self.current
            and self.current.state in (State.APPLIED, State.REVERTED)
            and not self.writing
        )
        for name in pages.keys() - self.pages.keys():
            self.choose.append_text(name)
        self.source, self.pages, self.source_id = source, pages, source_id
        self.voice.references = {
            o.ref for page in pages.values() for o in page.items if o.ref
        }
        if self.reply_to and self.reply_to["revision"] != self.queue.revision:
            self.destination.set_text("返信先を再確認してください")
        if self.current:
            self.show_job()
            if outdated_revert and self.revert.get_visible():
                self.status.set_text(
                    f"保存版が更新されました。「{self.revert.get_label()}」で差分を再確認してください。"
                )
        else:
            self.reset_tabs()
            self.status.set_text("新しい保存版を表示中")
        if self.canvas.page is not self.pages[self.choose.get_active_text()]:
            self.switch()
        self.draft_changed()
        self.show_connection(None)
        self.watch.start(source, self.path, pages)

    def start_job(self, job):
        source, pages = job.origin or (self.source, self.pages)
        job.origin = None
        restoring = bool(job.specs)
        rechecking = job.rechecking

        def checking():
            self.queue.checking(job)
            self.requests.update_times(self.queue)
            if self.current is job:
                self.status.set_text(f"#{job.number}　{job.status}")
            return False

        def work():
            if restoring:
                GLib.idle_add(checking)
                summary, options = revalidate(
                    job, source, pages, comparison.validate_options
                )
            else:
                summary, options = comparison.prepare(
                    source,
                    pages,
                    job.request,
                    job.image,
                    job.multiple,
                    on_check=lambda: GLib.idle_add(checking),
                )
            return (summary, options), source.locked_files() if options else ()

        def done(result, error):
            proposal, locks = result if result is not None else (None, ())
            self.queue.finish(job, proposal, error, locks=locks)
            if self.refreshing and job.state == State.READY:
                job.state = State.REVIEW
            if (
                rechecking
                and job.state == State.REVIEW
                and self.reply_to
                and self.reply_to["number"] == job.number
                and self.reply_to.get("choice") == job.option.title
            ):
                # Never silently attach a reply to a different alternative.
                self.set_reply(job.reply_context(self.queue.revision))
            if not restoring or rechecking:
                self.notify_completion(job)
            if self.current is job:
                self.show_job()
            self.schedule()

        if self.current is job:
            self.show_job()
        background(work, done)

    def select_job(self, job):
        self.current = job
        if job.archived:
            self.last_archived = job.number
            self.show_job()
            return
        self.last_active = job.number
        self.draft_changed()
        if job.state == State.SAVED:
            job.error = ""
            job.state = State.QUEUED
            self.show_job()
            self.schedule()
        else:
            self.show_job(preview=True)

    def show_job(self, preview=False):
        self.revert_task = self.revert_preview = None
        job = self.current
        self.clear_choices()
        self.reset_tabs()
        self.snapshot.set_tooltip_text(
            f"送信画像　{job.created[:16].replace('T', ' ')}"
        )
        self.reject.set_label("待機を取消" if job.state == State.QUEUED else "破棄")
        if job.option:
            for i, option in enumerate(job.options):
                choice = Gtk.ToggleButton(label=option.title)
                choice.get_child().set_ellipsize(3)
                choice.get_child().set_max_width_chars(13)
                choice.set_tooltip_text(option.title + "\n" + option.summary)
                choice.connect("clicked", lambda _, index=i: self.choose_option(index))
                self.choices.add(choice)
            self.choices.show_all()
            self.choose_option(job.index, preview)
        else:
            self.compare.set_active(0)
            if job.findings:
                self.show_findings(job.findings)
            message = {
                State.STALE: "保存版が変わりました。最新の図面で再依頼してください。",
                State.INTERRUPTED: "前回の処理が中断されました。保存版を確認してから再依頼してください。",
                State.SAVED: "候補を復元できませんでした。「再検査」で保存した案を再確認できます。",
                State.RUNNING: "処理中も図面を操作し、別の依頼を送信できます。",
                State.QUEUED: "実行枠が空くと送信されます。",
            }.get(job.state, "")
            if job.specs and job.state in (State.RUNNING, State.QUEUED):
                message = "保存した変更案を再検査します。Codex への再送信や自動反映は行いません。"
            if job.archived and job.state == State.SAVED:
                message = "スレッドを復元すると、この案を再検査して差分を確認できます。"
            if job.state == State.APPLIED and not job.undo_record:
                message = "この履歴には取り消しに必要な保存時の差分がありません。"
            if job.state == State.REVERTED:
                if not job.undo_record:
                    message = "この履歴には再反映に必要な差分が残っていません。"
                elif job.archived:
                    message = "スレッドを復元すると、取り消した変更を再反映できます。"
                else:
                    message = (
                        "この変更は取り消し済みです。「再反映…」で差分を確認できます。"
                    )
            elif (
                job.state == State.APPLIED
                and not job.error
                and job.undo_record
                and job.undo_record.get("generation")
            ):
                message = "この変更を再反映しました。"
            proposals = [
                f"{s['title']}\n{s['summary']}" for s in job.specs if s["summary"]
            ]
            status = job.status
            if job.state == State.ANSWER:
                status += "　差分なし"
                self.issues.fill(
                    [],
                    "確認できる変更案はありません。保存版は「ERC / DRC」で検査できます。",
                )
            self.status.set_text(f"#{job.number}　{status}")
            self.log.set_text(
                "\n\n".join(
                    filter(
                        None,
                        [job.description, message, job.error, job.summary, *proposals],
                    )
                )
            )
            self.controls()

    def clear_choices(self):
        for child in self.choices.get_children():
            child.destroy()

    def choose_option(self, index, preview=True):
        if self.choosing:
            return
        self.choosing = True
        for i, child in enumerate(self.choices.get_children()):
            child.set_active(i == index)
        self.choosing = False
        job = self.current
        job.index = index
        self.draft_changed()
        self.display_option(job.option, preview)

    def display_option(self, option, preview):
        job = self.current
        reverting = option is self.revert_preview
        c = option.candidate
        if not reverting:
            self.apply.set_label(
                "保存して確定"
                if len(job.options) == 1
                else f"{option.title[0]}案を保存"
            )
        files = c.changed
        extra = f" ほか {len(files) - 1} 件" if len(files) > 1 else ""
        operation = f"#{job.number} の{option.title}" if reverting else "直接保存"
        self.save_target.set_text(f"{operation}　{files[0]}{extra}")
        target = "\n".join(str(c.source.root / name) for name in files)
        hint = (
            "KiCad の起動は不要です。バックアップを作成して次の原本に保存します。\n"
            + target
        )
        self.save_target.set_tooltip_text(hint)
        self.apply.set_tooltip_text(
            hint if not c.blocked else "検査の指摘を確認してください。"
        )
        self.reject.set_label("全案を破棄" if len(job.options) > 1 else "破棄")
        self.log.set_text("")
        if job.error and not reverting:
            self.log.insert_with_tags_by_name(
                self.log.get_end_iter(), job.error + "\n\n", "alert"
            )
        check = f"検査　新規 {c.added.total()} 件　解消 {c.fixed.total()} 件"
        if reverting:
            check = f"#{job.number} の{option.title}　" + check
        elif job.rebased:
            check = "再" + check
        self.log.insert_with_tags_by_name(
            self.log.get_end_iter(),
            check + ("　反映不可" if c.blocked else "") + "\n",
            "alert" if c.blocked else "title",
        )
        self.links.insert(option.changes)
        self.log.insert(self.log.get_end_iter(), (option.summary or job.summary) + "\n")
        if not reverting and option.summary and job.summary:
            self.log.insert(self.log.get_end_iter(), "\n" + job.summary + "\n")
        self.log.insert_with_tags_by_name(
            self.log.get_end_iter(), "\n" + job.description, "muted"
        )
        self.log.place_cursor(self.log.get_start_iter())
        self.show_findings(c.findings)
        self.tabs.set_current_page(0)
        if preview:
            if self.compare.get_active() == 2:
                self.switch()
            else:
                self.compare.set_active(2)
        state = (
            "反映不可"
            if c.blocked
            else f"{option.title}の確認"
            if reverting
            else job.status
        )
        hint = "　案を押すと差分を表示" if not preview else ""
        self.status.set_text(f"#{job.number}　{state}{hint}")
        self.requests.update_times(self.queue)
        self.controls()

    def jump_change(self, change):
        if self.busy or not self.option or change.page not in self.option.overlays:
            return
        self.compare.set_active(2)
        self.open_page(change.page)
        points = change.reveal(self.canvas.view)
        self.options.sync()
        self.canvas.refresh_selection()
        self.canvas.show_points(points, mark=False)
        self.status.set_text(f"#{self.current.number}　{change.title}")

    def show_findings(self, records):
        self.issues.fill(
            (
                (
                    f"{state}　{issue.title}\n{issue.page}　{issue.details}",
                    (
                        issue.page,
                        issue.points,
                        0 if state == "解消" or not self.option else 1,
                        issue.title,
                    ),
                )
                for state, issue in records
            ),
            "検査の指摘はありません。",
        )

    def inspect_source(self, *_):
        def done(result):
            _, records = result
            self.show_findings([("保存版", r) for r in records])
            self.tabs.set_current_page(1)
            self.status.set_text(
                f"検査完了　{len(records)} 件。項目をクリックすると移動します"
            )

        self.task("保存版のコピーを検査中…", lambda: scan(self.source), done)

    def jump(self, page, points, mode, title):
        if self.busy:
            return
        if page not in self.pages or not points:
            self.status.set_text("位置情報なし　" + title)
            return
        self.compare.set_active(mode)
        self.open_page(page)
        self.canvas.show_points(points, mark=True)
        self.status.set_text(title)

    def prepare_revert(self, *_):
        job = self.current
        if (
            not job
            or job.archived
            or job.state not in (State.APPLIED, State.REVERTED)
            or not job.undo_record
            or self.queue.requires_reload
            or self.busy
            or self.writing
            or self.refreshing
            or self.revert_task
            or self.revert_preview
        ):
            return
        source, pages, record = self.source, self.pages, job.undo_record
        reapply = job.reapplying
        action = "再反映" if reapply else "取り消し"
        task = self.revert_task = object()
        self.status.set_text(f"#{job.number}　{action}の差分を検査中…")
        self.controls()

        def done(result, error):
            if (
                self.revert_task is not task
                or self.current is not job
                or self.source is not source
            ):
                return
            self.revert_task = None
            if error or self.queue.requires_reload or self.refreshing:
                message = (
                    str(error) if error else "保存版の更新後に再度お試しください。"
                )
                self.show_job()
                self.log.insert_with_tags_by_name(
                    self.log.get_start_iter(),
                    f"{action}を中止しました。{message}\n\n",
                    "alert",
                )
                self.log.place_cursor(self.log.get_start_iter())
                self.status.set_text(f"#{job.number}　{action}を中止　{message}")
                return
            option, locks = result
            self.revert_preview = option
            self.revert_locks = blocking_locks(locks, option.candidate.changed)
            self.display_option(option, True)
            if option.changes:
                self.jump_change(option.changes[0])
            else:
                for name, page in pages.items():
                    file = (
                        source.main(".kicad_pcb")
                        if name == "基板"
                        else Path(page.source_file or "")
                    )
                    if file in option.candidate.changed:
                        self.open_page(name)
                        break

        background(
            lambda: restoration.preview(source, pages, record, reapply=reapply), done
        )

    def save_revert(self, *_):
        option = self.revert_preview
        if (
            not option
            or not self.confirm_revert.get_sensitive()
            or option.candidate.source is not self.source
            or not self.queue.begin_revert(
                self.current, option.candidate, reapply=self.current.reapplying
            )
        ):
            return
        self.write_option(
            self.current, option, auto=False, editor=False, reverting=True
        )

    def publish(self, auto, job=None, *, editor=False):
        job = job or self.current
        if (
            self.busy
            or self.refreshing
            or not job
            or not self.queue.begin_publish(job, auto, editor=editor)
        ):
            return
        self.write_option(job, job.option, auto=auto, editor=editor)

    def write_option(self, job, option, *, auto, editor, reverting=False):
        self.writing = True
        candidate = option.candidate
        if self.current is job:
            if reverting:
                status = "再反映して保存中" if job.reapplying else "元に戻して保存中"
            else:
                status = "KiCad に反映中" if editor else "ファイルに保存中"
            self.status.set_text(f"#{job.number}　{status}")
        self.requests.update_times(self.queue)
        if not self.persist():
            # Another instance may have archived or deleted this proposal.
            self.writing = False
            self.queue.published(
                job, None, ValueError("履歴を更新できないため反映を中止しました。")
            )
            self.notify_completion(job)
            if self.current is job:
                self.show_job()
            self.requests.update_times(self.queue)
            self.controls()
            if self.queue.working:
                GLib.idle_add(self.schedule)
            return
        self.controls()

        def work():
            if not editor:
                backup = candidate.publish(automatic=auto, approved=not auto)
                saved_id = fingerprint(candidate.result)
                record = (
                    restoration.transition_record(candidate, backup)
                    if reverting
                    else restoration.record(option, backup, saved_id)
                )
                return backup, candidate.result, option.pages, saved_id, record
            backup, saved = live_board.publish(candidate, approved=True)
            try:
                # KiCad may assign new IDs to pads or reformat the file on save.
                pages = drawing.load(saved)
            except Exception as exc:
                raise live_board.SyncRequired(
                    f"KiCad で保存済みです。表示の更新に失敗しました。再読込してください。\nバックアップ　{backup}"
                ) from exc
            return backup, saved, pages, fingerprint(saved), None

        def done(result, error):
            self.writing = False
            if reverting and self.current is job:
                self.revert_preview = None
            if error is None:
                backup, source, pages, source_id, record = result
                self.queue.published(
                    job, backup, None, source_id=source_id, undo_record=record
                )
                self.use_snapshot(source, pages, source_id)
            else:
                self.queue.published(job, None, error)
                if self.queue.requires_reload:
                    self.show_connection(self.connection)
                if self.current is job or self.queue.requires_reload and self.current:
                    self.show_job()
                self.watch.refresh()
            self.notify_completion(job)
            self.schedule()

        background(work, done)

    def discard(self, *_):
        job = self.current
        if (
            job
            and not job.archived
            and job.state in (State.QUEUED, State.REVIEW, State.SAVED)
        ):
            job.retire(State.DISCARDED)
            self.show_job()
            self.schedule()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("file", nargs="?", type=Path)
    args = parser.parse_args()
    if not Gtk.init_check()[0]:
        parser.error("グラフィカルセッションで起動してください")
    window = Review(args.file)
    window.present()
    Gtk.main()


if __name__ == "__main__":
    main()
