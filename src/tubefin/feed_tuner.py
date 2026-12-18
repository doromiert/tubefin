"""Edit Home ranking against a local sample without changing the live feed."""

from collections import Counter
from copy import copy

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, GObject, Gtk, Pango  # noqa: E402

from tubefin.recommendations import (  # noqa: E402
    DEFAULTS,
    LIMITS,
    interpret_prompt,
    terms,
    topics,
)


class TermPicker(Adw.ExpanderRow):
    """Edit a list as removable chips, including suggestions from this Home sample."""

    def __init__(self, title, icon, creators, sample, changed):
        super().__init__(title=title, use_markup=False, subtitle_lines=1)
        self.add_prefix(Gtk.Image(icon_name=icon))
        self.changed = changed
        self.values = []
        names = Counter(v.subtitle for v in sample if v.subtitle and "," not in v.subtitle)
        words = Counter(word for v in sample for word in sorted(topics(v)))
        self.suggestions = [v for v, _ in (names if creators else words).most_common(5)]
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=10,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12,
        )
        self.add_row(box)
        self.selected = Adw.WrapBox(child_spacing=6, line_spacing=6)
        box.append(self.selected)
        self.entry = Gtk.Entry(
            placeholder_text="Channel name or @handle" if creators else "Title phrase",
            secondary_icon_name="list-add-symbolic",
            max_length=1000,
        )
        self.entry.set_icon_tooltip_text(Gtk.EntryIconPosition.SECONDARY, "Add")
        self.entry.connect(
            "changed",
            lambda entry: changed(", ".join(terms(self.get_text() + "," + entry.get_text()))),
        )
        self.entry.connect("activate", self.commit)
        self.entry.connect("icon-release", self.commit)
        box.append(self.entry)
        self.suggested = Adw.WrapBox(child_spacing=6, line_spacing=6)
        box.append(self.suggested)

    def commit(self, *_):
        if self.entry.get_text().strip():
            self.set_text(self.get_text() + ", " + self.entry.get_text())

    def get_text(self):
        return ", ".join(self.values)

    def set_text(self, text):
        self.entry.set_text("")
        self.values = list(terms(text))
        self.set_subtitle(self.get_text())
        for box in (self.selected, self.suggested):
            while child := box.get_first_child():
                box.remove(child)
        self.selected.set_visible(bool(self.values))
        for value in self.values:
            self._chip(self.selected, value, True)
        for value in self.suggestions:
            if value.casefold() not in self.values:
                self._chip(self.suggested, value, False)
        self.suggested.set_visible(bool(self.suggested.get_first_child()))
        self.changed(self.get_text())

    def _chip(self, box, value, selected):
        content = Gtk.Box(spacing=6)
        content.append(
            Gtk.Label(label=value, ellipsize=Pango.EllipsizeMode.END, max_width_chars=24)
        )
        content.append(
            Gtk.Image(icon_name="window-close-symbolic" if selected else "list-add-symbolic")
        )
        button = Gtk.Button(
            child=content,
            tooltip_text=("Remove " if selected else "Add ") + value,
            css_classes=["pill"] if selected else ["pill", "flat"],
        )

        def toggle(*_):
            values = self.values.copy()
            if selected:
                values.remove(value)
            else:
                values.append(value)
            pending = self.entry.get_text()
            self.set_text(", ".join(values))
            self.entry.set_text(pending)

        button.connect("clicked", toggle)
        box.append(button)


class FeedTuner(Adw.Window):
    def __init__(self, parent, feed, sample, on_apply, thumbnails):
        super().__init__(transient_for=parent, modal=True, title="Tune Recommendations")
        self.set_default_size(960, 680)
        self.set_size_request(340, 320)
        self.draft = copy(feed)
        self.draft.options = feed.options.copy()
        self.sample = sample[:108]
        self.on_apply = on_apply
        self.controls = {}
        self.pending = 0
        self.updating = True
        self.interpreted = feed.options["prompt"]
        toolbar = Adw.ToolbarView()
        self.set_content(toolbar)
        header = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        header.pack_start(cancel)
        self.apply = Gtk.Button(label="Apply")
        self.apply.add_css_class("suggested-action")
        self.apply.connect("clicked", self._apply)
        header.pack_end(self.apply)
        toolbar.add_top_bar(header)
        self.stack = Adw.ViewStack(vexpand=True)
        self.split = Adw.OverlaySplitView(
            content=self.stack,
            sidebar_position=Gtk.PackType.END,
            min_sidebar_width=300,
            max_sidebar_width=360,
            sidebar_width_fraction=0.36,
        )
        toolbar.set_content(self.split)
        switcher = Adw.ViewSwitcher(
            stack=self.stack, halign=Gtk.Align.CENTER, policy=Adw.ViewSwitcherPolicy.WIDE
        )
        toolbar.add_top_bar(switcher)
        self.thumbnails = thumbnails
        self._build_preview(toolbar)

        def page(title, icon):
            view = Adw.PreferencesPage()
            self.stack.add_titled_with_icon(view, title.lower(), title, icon)
            return view

        def group(view, title="", description=""):
            section = Adw.PreferencesGroup(title=title, description=description)
            view.add(section)
            return section

        interests = page("Interests", "starred-symbolic")
        prompt = group(interests, "Describe your feed", "Try “Robotics under 30 minutes, no news”.")
        entry = Adw.EntryRow(title="What would you like to watch?")
        entry.get_delegate().set_max_length(1000)
        entry.connect("notify::text", lambda row, _: self._set("prompt", row.get_text()))
        entry.connect("entry-activated", self._interpret)
        self.controls["prompt"] = entry
        self.interpret = Gtk.Button(
            icon_name="go-next-symbolic",
            valign=Gtk.Align.CENTER,
            tooltip_text="Turn a description into local rules",
        )
        self.interpret.add_css_class("circular")
        self.interpret.add_css_class("suggested-action")
        self.interpret.connect("clicked", self._interpret)
        entry.add_suffix(self.interpret)
        prompt.add(entry)
        self.feedback = Gtk.Label(xalign=0, wrap=True, visible=False, margin_top=6)
        self.feedback.add_css_class("dim-label")
        prompt.add(self.feedback)

        preferences = group(interests, "Topics and channels")
        for key, title, icon in (
            ("preferred", "Show more of", "list-add-symbolic"),
            ("deprioritize", "Show less of", "list-remove-symbolic"),
            ("creators", "Favorite channels", "avatar-default-symbolic"),
            ("keywords", "Hidden title phrases", "view-conceal-symbolic"),
        ):
            picker = TermPicker(
                title,
                icon,
                key == "creators",
                self.sample,
                lambda value, k=key: self._set(k, value),
            )
            preferences.add(picker)
            self.controls[key] = picker
        self._switch(preferences, "only_matches", "Only show preferred topics or channels")
        reset = Gtk.Button(label="Reset All Tuning", halign=Gtk.Align.CENTER)
        reset.add_css_class("flat")
        reset.connect("clicked", lambda *_: self._fill(DEFAULTS))
        group(interests).add(reset)

        filters = page("Filters", "tubefin-filter-symbolic")
        history = Adw.ComboRow(
            title="Hide watched videos",
            model=Gtk.StringList.new(["Off", "Finished in TubeFin", "Any watch history"]),
        )
        history.connect("notify::selected", lambda row, _: self._set("history", row.get_selected()))
        self.controls["history"] = history
        group(
            filters, "Watch history", "Any watch history includes partial plays and synced views."
        ).add(history)
        duration = group(filters, "Video length", "Set a limit in minutes. Zero removes the limit.")
        age = group(filters, "Upload date", "Zero includes all dates. Some dates are estimates.")
        for section, key, title in (
            (duration, "min_minutes", "Minimum length"),
            (duration, "max_minutes", "Maximum length"),
            (age, "max_days", "Maximum age in days"),
        ):
            row = Adw.SpinRow.new_with_range(0, LIMITS[key], 1)
            row.set_title(title)
            row.connect("notify::value", lambda row, _, k=key: self._set(k, int(row.get_value())))
            self.controls[key] = row
            section.add(row)

        ranking = page("Ranking", "view-sort-descending-symbolic")
        weights = group(ranking, "Priorities", "Move a slider right to give it more influence.")
        for key, title, switch in (
            ("youtube_weight", "YouTube’s order", None),
            ("topic_weight", "Your topics", None),
            ("creator_weight", "Favorite channels", None),
            ("freshness", "Recent uploads", None),
            ("learning_weight", "Learn from viewing", "personalize"),
            ("discovery_weight", "New channels", "discovery"),
            ("diversity_weight", "Channel variety", "diversity"),
            ("repeat_weight", "Fewer repeats", "reduce_repeats"),
        ):
            if switch == "personalize":
                weights = group(ranking, "Personalization")
            row = Adw.ActionRow(title=title)
            weights.add(row)
            scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
            scale.set_size_request(236, -1)
            self.compact.add_setter(scale, "width-request", 118)
            scale.set_draw_value(True)
            scale.set_value_pos(Gtk.PositionType.RIGHT)
            scale.set_digits(0)
            scale.update_property([Gtk.AccessibleProperty.LABEL], [title])
            scale.connect(
                "value-changed", lambda scale, k=key: self._set(k, int(scale.get_value()))
            )
            self.controls[key] = scale
            row.add_suffix(scale)
            if switch:
                toggle = Gtk.Switch(valign=Gtk.Align.CENTER)
                toggle.update_property([Gtk.AccessibleProperty.LABEL], [title])
                toggle.connect(
                    "notify::active", lambda row, _, k=switch: self._set(k, row.get_active())
                )
                self.controls[switch] = toggle
                toggle.bind_property("active", scale, "sensitive", GObject.BindingFlags.SYNC_CREATE)
                row.add_suffix(toggle)
                if switch == "discovery":
                    self.discovery_row = row
        self.controls["personalize"].bind_property(
            "active", self.discovery_row, "sensitive", GObject.BindingFlags.SYNC_CREATE
        )
        self.add_breakpoint(self.compact)
        self._fill(self.draft.options)
        self.connect("close-request", self._closed)

    def _build_preview(self, toolbar):
        panel = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=18,
            margin_start=16,
            margin_end=16,
            margin_bottom=16,
        )
        heading = Gtk.Box()
        heading.append(
            Gtk.Label(label="Live preview", xalign=0, hexpand=True, css_classes=["title-3"])
        )
        close = Gtk.Button(
            icon_name="window-close-symbolic",
            visible=False,
            css_classes=["flat"],
            tooltip_text="Close preview",
        )
        close.connect("clicked", lambda *_: self.split.set_show_sidebar(False))
        heading.append(close)
        panel.append(heading)
        self.summary = Gtk.Label(xalign=0, wrap=True, css_classes=["dim-label"])
        panel.append(self.summary)
        self.preview = []
        self.rows = []
        for _ in range(8):
            row = Gtk.Box(spacing=12, margin_top=8)
            picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, can_shrink=True)
            frame = Gtk.AspectFrame(
                ratio=16 / 9,
                obey_child=False,
                child=picture,
                width_request=96,
                height_request=54,
                valign=Gtk.Align.CENTER,
                overflow=Gtk.Overflow.HIDDEN,
                css_classes=["card"],
            )
            row.append(frame)
            info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, valign=Gtk.Align.CENTER)
            title = Gtk.Label(
                xalign=0,
                wrap=True,
                lines=2,
                ellipsize=Pango.EllipsizeMode.END,
                css_classes=["heading"],
                max_width_chars=20,
            )
            channel = Gtk.Label(
                xalign=0,
                ellipsize=Pango.EllipsizeMode.END,
                css_classes=["caption", "dim-label"],
                max_width_chars=22,
            )
            info.append(title)
            info.append(channel)
            row.append(info)
            panel.append(row)
            self.preview.append(title)
            self.rows.append((row, frame, picture, channel))
        self.split.set_sidebar(
            Gtk.ScrolledWindow(child=panel, hscrollbar_policy=Gtk.PolicyType.NEVER)
        )
        show = Gtk.Button(visible=False, css_classes=["flat"])
        self.show_preview = show
        show.connect("clicked", lambda *_: self.split.set_show_sidebar(True))
        toolbar.add_bottom_bar(show)
        narrow = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 800sp"))
        narrow.add_setter(self.split, "collapsed", True)
        narrow.add_setter(self.split, "show-sidebar", False)
        narrow.add_setter(show, "visible", True)
        narrow.add_setter(close, "visible", True)
        self.compact = narrow

    def _show_video(self, index, item):
        row, frame, picture, channel = self.rows[index]
        row.set_visible(item is not None)
        if item is None:
            return
        self.preview[index].set_label(item.title)
        channel.set_label(item.subtitle or "")
        url = item.thumbnail_url
        frame.set_visible(bool(url))
        if not url or url == getattr(picture, "url", None):
            return
        picture.url = url
        picture.set_paintable(None)

        def loaded(path):
            if picture.url == url and path:
                picture.set_filename(str(path))

        self.thumbnails.load(url, loaded)

    def _switch(self, group, key, title):
        row = Adw.SwitchRow(title=title)
        row.connect("notify::active", lambda row, _: self._set(key, row.get_active()))
        group.add(row)
        self.controls[key] = row
        return row

    def _set(self, key, value):
        if self.updating:
            return
        self.draft.options[key] = value
        if key == "prompt":
            self.feedback.set_visible(False)
        if self.pending:
            GLib.source_remove(self.pending)
        self.pending = GLib.timeout_add(90, self._preview)

    def _fill(self, values):
        self.updating = True
        for key, control in self.controls.items():
            if key not in values:
                continue
            value = values[key]
            self.draft.options[key] = value
            if isinstance(control, (Adw.EntryRow, TermPicker)):
                control.set_text(value)
            elif isinstance(control, (Adw.SwitchRow, Gtk.Switch)):
                control.set_active(value)
            elif isinstance(control, Adw.ComboRow):
                control.set_selected(value)
            else:
                control.set_value(value)
        self.updating = False
        self.interpreted = self.draft.options["prompt"]
        self.feedback.set_visible(False)
        self._preview()

    def _interpret(self, *_):
        rules = interpret_prompt(self.draft.options["prompt"])
        self._fill(rules)
        changes = []
        if "history" in rules:
            changes.append("Hide watched" if rules["history"] else "Include watched")
        if "min_minutes" in rules:
            changes.append(f"Minimum {rules['min_minutes']} minutes")
        if "max_minutes" in rules:
            changes.append(f"Maximum {rules['max_minutes']} minutes")
        if "max_days" in rules:
            changes.append(f"Last {rules['max_days']} days")
        self.feedback.set_label(
            (" · ".join(changes) or "Review your updated interests.")
            if rules
            else "No rules recognized. Enter topics or filters below."
        )
        self.feedback.set_visible(True)

    def _preview(self):
        if self.pending:
            GLib.source_remove(self.pending)
            self.pending = 0
        options = self.draft.options
        error = ""
        if options["max_minutes"] and options["min_minutes"] > options["max_minutes"]:
            error = "Minimum duration exceeds maximum duration."
        elif options["only_matches"] and not (
            terms(options["preferred"]) or terms(options["creators"])
        ):
            error = "Enter a preferred topic or channel for this filter."
        elif options["prompt"].strip() and options["prompt"] != self.interpreted:
            error = "Press Enter to preview your description."
        self.apply.set_sensitive(not error)
        ranked = (
            self.draft.rank([v for v in self.sample if self.draft.allows(v)]) if not error else []
        )
        message = f"{len(ranked)} of {len(self.sample)} videos match"
        if not self.sample:
            message = "Load Home to preview your ranking."
        elif not ranked:
            message = "No matches in this batch. Try broader filters."
        self.summary.set_label(error or message)
        self.show_preview.set_label(
            "Review settings" if error else f"Preview · {len(ranked)} of {len(self.sample)}"
        )
        for i in range(len(self.preview)):
            self._show_video(i, ranked[i] if i < len(ranked) else None)
        return GLib.SOURCE_REMOVE

    def _apply(self, *_):
        for control in self.controls.values():
            if isinstance(control, TermPicker):
                control.commit()
        self._preview()
        if self.apply.get_sensitive():
            self.on_apply(self.draft.options)
            self.close()

    def _closed(self, *_):
        if self.pending:
            GLib.source_remove(self.pending)
            self.pending = 0
        return False
