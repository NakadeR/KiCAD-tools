"""Per-page display and selection controls for the drawing area."""

from collections import Counter

from .gtk import Gtk, Gdk
from .jobs import State
from .navigation import Target, counterparts, search, targets
from .items import KINDS


class Checklist:
    def __init__(self, title, refresh, dock=False):
        self.title = title
        self.refresh = refresh
        self.updating = False
        self.dock = dock
        self.button = (Gtk.ToggleButton if dock else Gtk.MenuButton)(label=title)
        self.content = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, margin=6, spacing=6
        )
        if dock:
            self.button.set_active(True)

        else:
            popover = Gtk.Popover.new(self.button)
            popover.add(self.content)
            self.button.set_popover(popover)

    def configure(self, labels, excluded, presets=None, view=None):
        self.excluded = excluded
        self.view = view
        self.layer_buttons = {}
        for child in self.content.get_children():
            child.destroy()
        toolbar = Gtk.Box(spacing=3)
        self.content.add(toolbar)
        for title, enabled in {
            **(presets or {}),
            "全": set(labels),
            "なし": set(),
        }.items():
            button = Gtk.Button(label=title)
            if self.dock:
                compact = Gtk.CssProvider()
                compact.load_from_data(b"button { padding: 2px 4px; min-width: 16px; }")
                button.get_style_context().add_provider(
                    compact, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )
            button.connect("clicked", self.preset, enabled)
            toolbar.add(button)
        entries = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.checks = {}
        section = None
        for name, label in labels.items():
            check = Gtk.CheckButton(active=name not in excluded)
            check.connect("toggled", self.changed, name)
            self.checks[name] = check
            if not self.dock:
                check.set_label(label)
                entries.add(check)
                continue
            group = "銅箔層" if name.endswith(".Cu") else "その他のレイヤー"
            if group != section:
                section = group
                entries.add(
                    Gtk.Label(label=section, xalign=0, margin_top=6, margin_bottom=3)
                )
            row = Gtk.Box()
            check.set_tooltip_text(f"{label} の表示・非表示")
            row.pack_start(check, False, False, 0)
            layer = Gtk.ToggleButton(relief=Gtk.ReliefStyle.NONE)
            line = Gtk.Box(spacing=6)
            line.pack_start(
                Gtk.Label(label=label, ellipsize=3, xalign=0), True, True, 0
            )
            action = Gtk.Label(label="単独")
            line.pack_end(action, False, False, 0)
            layer.add(line)
            layer.set_tooltip_text(
                f"{label} を強調。他の表示層を薄く表示します。もう一度押すと解除します"
            )
            layer.connect("clicked", self.solo, name)
            self.layer_buttons[name] = (layer, action)
            row.pack_start(layer, True, True, 0)
            entries.add(row)
        if self.dock:
            scroll = Gtk.ScrolledWindow(
                min_content_width=158, hscrollbar_policy=Gtk.PolicyType.NEVER
            )
            scroll.add(entries)
            self.content.pack_start(scroll, True, True, 0)
        else:
            self.content.add(entries)
        for child in self.content.get_children():
            child.show_all()
        self.content.set_visible(True)
        self.button.set_sensitive(bool(labels))
        self.sync_rows()

    def solo(self, button, name):
        if self.updating:
            return
        self.view.focus_layer = None if self.view.focus_layer == name else name
        self.sync_rows()
        self.refresh()

    def preset(self, button, enabled):
        if self.view:
            self.view.focus_layer = None
        self.excluded.clear()
        self.excluded.update(self.checks.keys() - enabled)
        self.sync_rows()
        self.refresh()

    def sync_rows(self):
        self.updating = True
        focus = self.view.focus_layer if self.view else None
        for name, check in self.checks.items():
            check.set_active(name not in self.excluded or name == focus)
            if name in self.layer_buttons:
                button, action = self.layer_buttons[name]
                button.set_active(name == focus)
                action.set_text("解除" if name == focus else "単独")
        count = sum(c.get_active() for c in self.checks.values())
        self.button.set_label(
            f"{self.title}  {count}/{len(self.checks)}" if self.checks else self.title
        )
        self.updating = False

    def changed(self, check, name):
        if self.updating:
            return
        if check.get_active():
            self.excluded.discard(name)
        else:
            self.excluded.add(name)
            if self.view and self.view.focus_layer == name:
                self.view.focus_layer = None
        self.sync_rows()
        self.refresh()


class NetList(Gtk.Box):
    def __init__(self, canvas, navigate):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=6)
        self.canvas = canvas
        self.page = None
        self.entry = Gtk.SearchEntry(
            placeholder_text="ネット名で絞り込み", width_chars=10
        )
        self.add(self.entry)
        self.store = Gtk.ListStore(str, int)
        self.filtered = self.store.filter_new()
        self.filtered.set_visible_func(
            lambda model, it, *_: (
                self.entry.get_text().casefold() in model[it][0].casefold()
            )
        )
        self.entry.connect("changed", lambda *_: self.filtered.refilter())
        self.table = table = Gtk.TreeView(
            model=Gtk.TreeModelSort(model=self.filtered),
            headers_visible=True,
            enable_search=False,
        )
        for i, title in enumerate(("ネット名", "パッド")):
            cell = Gtk.CellRendererText(ellipsize=3)
            col = Gtk.TreeViewColumn(title, cell, text=i)
            col.set_expand(i == 0)
            col.set_sort_column_id(i)
            table.append_column(col)
        table.set_tooltip_column(0)
        table.get_selection().connect("changed", self.highlight)
        table.connect(
            "row-activated",
            lambda widget, path, col: navigate(
                Target("基板", "net", widget.get_model()[path][0])
            ),
        )
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.add(table)
        self.pack_start(scroll, True, True, 0)
        self.add(Gtk.Label(label="ダブルクリックで移動"))

    def sync(self, page):
        if self.page is page:
            return
        self.page = page
        self.store.clear()
        if page and page.board:
            pads = Counter(o.net for o in page.items if o.kind == "pad")
            for net in sorted({o.net for o in page.items if o.net}, key=str.casefold):
                self.store.append([net, pads[net]])

    def highlight(self, selection):
        model, it = selection.get_selected()
        if it is not None and self.canvas.page is self.page:
            view = self.canvas.view
            view.net = model[it][0]
            view.selection.clear()
            view.region = None
            self.canvas.refresh_selection()


class DisplayControls(Gtk.Box):
    def __init__(self, canvas, navigate):
        super().__init__(spacing=10, margin=6)
        self.canvas = canvas
        self.layers = Checklist("レイヤー", canvas.refresh_selection, dock=True)
        self.dock = Gtk.Notebook(no_show_all=True)
        self.net_list = NetList(canvas, navigate)
        self.dock.append_page(self.layers.content, Gtk.Label(label="レイヤー"))
        self.dock.append_page(self.net_list, Gtk.Label(label="ネット"))
        self.layers.content.show()
        self.net_list.show_all()
        self.dock.set_current_page(0)
        self.layers.button.connect(
            "toggled", lambda b: self.dock.set_visible(b.get_active())
        )
        self.parent_sheet = Gtk.Button(label="親シートへ", no_show_all=True)
        self.parent_sheet.connect(
            "clicked", lambda *_: canvas.open_page(canvas.page.parent)
        )
        self.add(self.parent_sheet)
        self.types = Checklist("選択対象", canvas.refresh_selection)
        self.nets = Gtk.CheckButton(label="ネット名")
        self.fills = Gtk.CheckButton(label="ベタ", no_show_all=True)
        self.fills.set_tooltip_text("保存済みのゾーン塗りつぶしを表示。オフで輪郭のみ")
        self.nets.connect("toggled", self.toggle, "show_nets")
        self.fills.connect("toggled", self.toggle, "fills")
        for widget in (self.layers.button, self.nets, self.fills, self.types.button):
            self.add(widget)
        clear = Gtk.Button(label="選択解除")
        clear.connect("clicked", lambda *_: canvas.clear_selection())
        self.pack_end(clear, False, False, 0)

    def toggle(self, button, key):
        view = self.canvas.view
        if getattr(view, key) != button.get_active():
            setattr(view, key, button.get_active())
            self.canvas.refresh_selection()

    def sync(self):
        page, view = self.canvas.page, self.canvas.view
        self.parent_sheet.set_visible(bool(page.parent))
        self.nets.set_active(view.show_nets)
        self.fills.set_visible(page.board)
        self.fills.set_active(view.fills)
        labels = {
            key: key if key == alias else f"{key}　{alias}"
            for key, alias in page.layers.items()
        }
        self.layers.button.set_visible(page.board)
        self.dock.set_visible(page.board and self.layers.button.get_active())
        self.net_list.sync(page if page.board else None)
        self.layers.configure(
            labels,
            view.hidden,
            {
                "標準": set(labels) - page.initial_hidden(),
                "表": {"F.Cu", "F.Silkscreen", "Edge.Cuts"},
                "裏": {"B.Cu", "B.Silkscreen", "Edge.Cuts"},
            },
            view=view,
        )
        kinds = {obj.kind for obj in page.items}
        self.types.configure(
            {k: v for k, v in KINDS.items() if k in kinds}, view.excluded
        )


class Navigator(Gtk.Box):
    def __init__(self, go):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.go = go
        self.index = []
        self.pages = None
        self.current = None
        self.matches = []
        self.position = None
        bar = Gtk.Box(spacing=4)
        self.add(bar)
        self.entry = Gtk.SearchEntry(placeholder_text="部品番号・ネット名   Ctrl+F")
        self.entry.connect("changed", self.find)
        self.entry.connect("activate", lambda *_: self.step(1))
        self.entry.connect("stop-search", lambda entry: entry.set_text(""))
        bar.pack_start(self.entry, True, True, 0)
        for title, delta in (("前", -1), ("次", 1)):
            button = Gtk.Button(label=title)
            button.connect("clicked", lambda _, amount=delta: self.step(amount))
            bar.add(button)
        self.hint = Gtk.Label(
            xalign=0, ellipsize=3, max_width_chars=30, no_show_all=True
        )
        self.add(self.hint)
        self.jump = Gtk.Button(no_show_all=True)
        self.jump.connect("clicked", self.jump_to)
        self.add(self.jump)

    def update(self, pages, current, canvas):
        if self.pages is not pages:
            self.pages = pages
            self.index = list(targets(pages))
            self.current = current
            self.find()
        self.current = current
        self.destinations = counterparts(
            pages, current, canvas.selected, canvas.view.net
        )
        self.jump.set_visible(bool(self.destinations))
        if self.destinations:
            target = self.destinations[0]
            direction = "回路図へ" if canvas.page.board else "基板へ"
            label = (
                f"{target.name} を{direction}"
                if len(self.destinations) == 1
                else f"{direction}　{len(self.destinations)} 候補 ▾"
            )
            self.jump.set_label(label)
            self.jump.get_child().set_max_width_chars(30)
            self.jump.get_child().set_ellipsize(2)
            self.jump.set_tooltip_text(target.title)

    def jump_to(self, button):
        if len(self.destinations) == 1:
            self.follow(self.destinations[0])
            return
        menu = Gtk.Menu()
        for target in self.destinations:
            option = Gtk.MenuItem(label=target.title)
            option.connect("activate", lambda _, t=target: self.follow(t))
            menu.append(option)
        menu.show_all()
        menu.popup_at_widget(
            button, Gdk.Gravity.SOUTH_WEST, Gdk.Gravity.NORTH_WEST, None
        )

    def find(self, *_):
        query = self.entry.get_text()
        self.matches = search(self.index, query, self.current)
        self.position = None
        self.hint.set_visible(bool(query.strip()))
        self.hint.set_text(
            f"{len(self.matches)} 件　{self.matches[0].title}"
            if self.matches
            else "該当する部品・ネットがありません"
        )

    def follow(self, target):
        self.go(target)
        if target in self.matches:
            self.position = self.matches.index(target)
            self.hint.set_text(
                f"{self.position + 1}/{len(self.matches)}　{target.title}"
            )

    def step(self, delta):
        if not self.matches:
            return
        pos = self.position if self.position is not None else (-1 if delta > 0 else 0)
        self.position = (pos + delta) % len(self.matches)
        target = self.matches[self.position]
        self.hint.set_text(f"{self.position + 1}/{len(self.matches)}　{target.title}")
        self.go(target)
        self.entry.grab_focus_without_selecting()


class JumpList(Gtk.ScrolledWindow):
    """Compact list of KiCad report items."""

    def __init__(self, go):
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.go = go
        self.rows = Gtk.ListStore(str, object)
        table = Gtk.TreeView(
            model=self.rows, headers_visible=False, activate_on_single_click=True
        )
        cell = Gtk.CellRendererText(wrap_width=292, wrap_mode=2, ypad=6)
        table.append_column(Gtk.TreeViewColumn("", cell, text=0))
        table.connect("row-activated", self.activate)
        self.add(table)

    def activate(self, widget, path, column):
        target = self.rows[path][1]
        if target:
            self.go(*target)

    def fill(self, rows, empty):
        self.rows.clear()
        for label, target in rows:
            self.rows.append([label, target])
        if not len(self.rows):
            self.rows.append([empty, None])


class ChangeLinks:
    """Inline proposal links with a scrollable index for large changes."""

    def __init__(self, text_view, jump):
        self.view = text_view
        self.jump = jump

    def insert(self, changes):
        if not changes:
            return
        log = self.view.get_buffer()
        anchor = log.create_child_anchor(log.get_end_iter())
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, margin_bottom=5)
        # Text anchors use the minimum requisition, which would collapse every
        # ellipsized label to a single glyph.
        box.set_size_request(304, -1)
        self.view.add_child_at_anchor(box, anchor)
        for change in changes[:3]:
            title = " ".join(change.title.split())
            button = Gtk.Button(name="change-link")
            row = Gtk.Box(spacing=6)
            label = Gtk.Label(label=title, xalign=0, ellipsize=3, max_width_chars=31)
            row.pack_start(label, True, True, 0)
            row.pack_end(
                Gtk.Image.new_from_icon_name("go-jump-symbolic", Gtk.IconSize.MENU),
                False,
                False,
                0,
            )
            button.add(row)
            button.get_accessible().set_name(title)
            button.set_tooltip_text(f"{change.page}　{title} を拡大表示")
            button.connect("clicked", lambda _, item=change: self.jump(item))
            box.add(button)
        if len(changes) > 3:
            more = Gtk.MenuButton(label=f"全 {len(changes)} 件の変更箇所を見る")
            popover = Gtk.Popover.new(more)
            more.set_popover(popover)
            more.connect("toggled", self.expand, popover, changes)
            box.add(more)
        box.show_all()
        log.insert(log.get_end_iter(), "\n")

    def expand(self, button, popover, changes):
        if button.get_active() and not popover.get_child():

            def jump(change):
                popover.popdown()
                self.jump(change)

            index = JumpList(jump)
            index.set_size_request(330, 260)
            index.fill(((f"{c.page}　{c.title}", (c,)) for c in changes), "")
            popover.add(index)
            index.show_all()


class JobList(Gtk.ScrolledWindow):
    """Threads of requests and replies, independent of the editor draft."""

    def __init__(self, select):
        super().__init__(min_content_height=112)
        self.set_shadow_type(Gtk.ShadowType.IN)
        self.rows = Gtk.TreeStore(str, str, str, object)
        self.by_number = {}
        self.selected = None
        self.table = Gtk.TreeView(
            model=self.rows, enable_search=False, enable_tree_lines=True
        )
        for index, title in enumerate(("依頼・返信", "状態", "残り目安")):
            cell = Gtk.CellRendererText(ypad=2)
            column = Gtk.TreeViewColumn(title, cell, text=index)
            if index == 0:
                cell.set_property("ellipsize", 3)
                cell.set_property("width_chars", 12)
                column.set_expand(True)
            elif index == 1:
                column.set_cell_data_func(cell, self.color_state)
            self.table.append_column(column)
        self.table.connect("query-tooltip", self.tooltip)
        self.table.set_has_tooltip(True)
        self.selection = self.table.get_selection()
        self.selection.set_mode(Gtk.SelectionMode.BROWSE)
        self.handler = self.selection.connect("changed", self.changed, select)
        self.add(self.table)
        self.get_hadjustment().connect("changed", self.reveal_indent)

    def color_state(self, column, cell, model, it, *_):
        job = model[it][3]
        color = {
            State.RUNNING: "#a9c0ff",
            State.REVIEW: "#ffbbef",
            State.APPLIED: "#8ee7be",
            State.FAILED: "#ff9baf",
            State.STALE: "#ffd29b",
        }.get(job.state, "#d8d7db")
        if job.target_locks and not job.editor_target:
            color = "#ffd29b"
        cell.set_property("foreground", color)

    def tooltip(self, table, x, y, keyboard, tip):
        hit = table.get_tooltip_context(x, y, keyboard)
        if hit[0]:
            job = self.rows[hit.path][3]
            tip.set_text(
                job.created[:16].replace("T", " ")
                + "\n"
                + job.description
                + "\n残り時間は初期値または直近の実績による概算です。"
            )
            return True
        return False

    def changed(self, selection, select):
        model, row = selection.get_selected()
        if row is not None and model[row][3] is not self.selected:
            self.selected = model[row][3]
            self.reveal_indent(self.get_hadjustment())
            select(self.selected)

    def reveal_indent(self, adjustment):
        # Very deep threads may scroll horizontally without widening the sidebar.
        if adjustment.get_upper() <= adjustment.get_page_size():
            return
        model, row = self.selection.get_selected()
        if row is not None and self.table.get_realized():
            area = self.table.get_cell_area(
                model.get_path(row), self.table.get_column(0)
            )
            adjustment.set_value(max(0, area.x - adjustment.get_page_size() / 4))

    @staticmethod
    def title(job):
        title = " ".join(job.request["instruction"].split())
        prefix = "自動 " if job.automatic and not job.rebased else ""
        return f"#{job.number}  {prefix}{title}"

    def append(self, job):
        parent = job.request.get("reply_to")
        parent_row = self.by_number.get(parent["number"]) if parent else None
        self.by_number[job.number] = self.rows.append(
            parent_row, [self.title(job), job.status, "—", job]
        )

    def select_number(self, number):
        path = self.rows.get_path(self.by_number[number])
        self.table.expand_to_path(path)
        self.table.set_cursor(path)
        self.table.scroll_to_cell(path, None, False, 0, 0)

    def reset(self, jobs, selected_number=None):
        # Browsing a model as it is cleared can otherwise select interim rows.
        with self.selection.handler_block(self.handler):
            self.rows.clear()
            self.by_number.clear()
            self.selected = None
            for job in jobs:
                self.append(job)
            self.table.expand_all()
        if self.by_number:
            if selected_number not in self.by_number:
                selected_number = next(reversed(self.by_number))
            self.select_number(selected_number)

    def add_job(self, job):
        self.append(job)
        self.select_number(job.number)

    def update_times(self, queue):
        times = queue.estimates()
        for it in self.by_number.values():
            row = self.rows[it]
            job = row[3]
            seconds = times.get(job)
            label = "—"
            if seconds is not None:
                label = (
                    f"約 {seconds // 60}:{seconds % 60:02}"
                    if seconds > 0
                    else "目安超過"
                )
            if row[1] != job.status or row[2] != label:
                self.rows.set(row.iter, 0, self.title(job), 1, job.status, 2, label)
