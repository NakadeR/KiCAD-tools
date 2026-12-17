"""Non-blocking dictation and opt-in corrections in the instruction composer."""

from . import speech
from .gtk import Gtk, GLib, background


class VoiceBar(Gtk.Box):
    def __init__(self, view, notify, status, selected):
        super().__init__(spacing=5)
        self.view = view
        self.buffer = view.get_buffer()
        self.notify = notify
        self.status = status
        self.recording = None
        self.references = set()
        self.selected = selected
        self.mic = Gtk.Button(label="音声入力")
        self.mic.set_image(
            Gtk.Image.new_from_icon_name(
                "audio-input-microphone-symbolic", Gtk.IconSize.BUTTON
            )
        )
        self.mic.set_always_show_image(True)
        self.mic.set_tooltip_text(
            "クリックで録音開始・停止（最長60秒）。音声は端末内で処理します。"
        )
        self.mic.connect("clicked", self.toggle)
        self.add(self.mic)
        self.correct = Gtk.MenuButton(label="訂正候補", no_show_all=True)
        self.correct.connect("toggled", self.suggest)
        self.popover = Gtk.Popover.new(self.correct)
        self.correct.set_popover(self.popover)
        self.add(self.correct)
        self.buffer.connect("changed", self.changed)

    def changed(self, *_):
        self.popover.popdown()
        text = self.buffer.get_text(*self.buffer.get_bounds(), False)
        self.suggestions = list(speech.corrections(text, self.references))
        self.correct.set_visible(bool(self.suggestions))

    def suggest(self, button):
        if not button.get_active():
            return
        if child := self.popover.get_child():
            child.destroy()
        choices = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin=6, spacing=3)
        self.popover.add(choices)
        for start, end, replacement in self.suggestions[:10]:
            old = self.buffer.get_text(
                self.buffer.get_iter_at_offset(start),
                self.buffer.get_iter_at_offset(end),
                False,
            )
            choice = Gtk.Button(label=f"{old}  →  {replacement}")
            choice.connect("clicked", self.replace, start, end, replacement)
            choices.add(choice)
        choices.show_all()

    def replace(self, _, start, end, replacement):
        self.buffer.begin_user_action()
        self.buffer.delete(
            self.buffer.get_iter_at_offset(start), self.buffer.get_iter_at_offset(end)
        )
        self.buffer.insert(self.buffer.get_iter_at_offset(start), replacement)
        self.buffer.end_user_action()
        self.view.grab_focus()

    def recognizing(self):
        self.mic.set_label("認識中…")
        self.mic.set_sensitive(False)
        return False

    def toggle(self, *_):
        if self.recording:
            self.recording.stop()
            self.recognizing()
            return
        try:
            references = dict.fromkeys([*self.selected(), *sorted(self.references)])
            self.recording = speech.Recording(tuple(references))
        except (OSError, RuntimeError) as exc:
            self.status.set_text(str(exc))
            return
        self.mic.set_label("録音停止")
        self.mic.get_style_context().add_class("recording")
        self.notify()

        def done(text, error):
            self.recording = None
            self.mic.get_style_context().remove_class("recording")
            self.mic.set_label("音声入力")
            self.mic.set_sensitive(True)
            if error:
                self.status.set_text(str(error))
            else:
                separator = "\n" if self.buffer.get_char_count() else ""
                self.buffer.insert(self.buffer.get_end_iter(), separator + text)
                self.view.scroll_to_mark(self.buffer.get_insert(), 0, False, 0, 0)
                self.status.set_text(
                    "音声を追加しました。内容を確認して送信してください"
                )
            self.notify()

        background(
            lambda: self.recording.finish(lambda: GLib.idle_add(self.recognizing)), done
        )
