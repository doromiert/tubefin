"""Edit Home ranking against a local sample without changing the live feed."""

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
)


class FeedTuner(Adw.Window):
    def __init__(self, parent, feed, sample, on_apply):
        super().__init__(transient_for=parent, modal=True, title="Tune Recommendations")
        self.set_default_size(620, 740)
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
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=20,
            margin_top=16,
            margin_bottom=20,
            margin_start=16,
            margin_end=16,
        )
        toolbar.set_content(Gtk.ScrolledWindow(child=box, hscrollbar_policy=Gtk.PolicyType.NEVER))

        def group(title, description):
            section = Adw.PreferencesGroup(title=title, description=description)
            box.append(section)
            return section

        prompt = group(
            "What would you like to watch?",
            "Try “Linux and robotics under 30 minutes from the last week, "
            "no politics, hide watched”. TubeFin reads simple English rules locally.",
        )
        entry = self._entry(prompt, "prompt", "Describe your feed")
        entry.connect("entry-activated", self._interpret)
        self.interpret = Gtk.Button(label="Read prompt", halign=Gtk.Align.END)
        self.interpret.set_margin_top(8)
        self.interpret.connect("clicked", self._interpret)
        prompt.add(self.interpret)
        self.feedback = Gtk.Label(xalign=0, wrap=True, visible=False)
        self.feedback.add_css_class("dim-label")
        prompt.add(self.feedback)

        topics = group(
            "Topics and channels",
            "Separate phrases with commas. Topics match titles. "
            "Use exact channel names or @handles.",
        )
        self._entry(topics, "preferred", "Show more of")
        self._entry(topics, "deprioritize", "Show less of")
        self._entry(topics, "creators", "Favorite channels")
        self._entry(topics, "keywords", "Always hide these title phrases")
        self._switch(topics, "only_matches", "Only show preferred topics or channels")

        filters = group(
            "Video filters",
            "Zero means no limit. Videos with unknown length or "
            "date are excluded when that limit is set. Dates can be estimates.",
        )
        history = Adw.ComboRow(
            title="Hide watched videos",
            model=Gtk.StringList.new(
                [
                    "Off",
                    "Finished in TubeFin",
                    "All local and synced history",
                ]
            ),
        )
        history.connect("notify::selected", lambda row, _: self._set("history", row.get_selected()))
        self.controls["history"] = history
        filters.add(history)
        for key, title in (
            ("min_minutes", "Minimum minutes"),
            ("max_minutes", "Maximum minutes"),
            ("max_days", "Maximum age in days"),
        ):
            row = Adw.SpinRow.new_with_range(0, LIMITS[key], 1)
            row.set_title(title)
            row.connect("notify::value", lambda row, _, k=key: self._set(k, int(row.get_value())))
            self.controls[key] = row
            filters.add(row)

        weights = group(
            "Ranking strength",
            "Each slider controls one influence on the order "
            "within a batch. Zero turns it off. Filters always apply.",
        )
        for key, title, switch in (
            ("youtube_weight", "YouTube’s original order", None),
            ("topic_weight", "Topic preferences", None),
            ("creator_weight", "Favorite channels", None),
            ("freshness", "Recent uploads", None),
            ("learning_weight", "Learn from viewing", "personalize"),
            ("discovery_weight", "Discover new channels", "discovery"),
            ("diversity_weight", "Mix channels", "diversity"),
            ("repeat_weight", "Reduce skipped videos", "reduce_repeats"),
        ):
            row = Adw.ActionRow(title=title)
            weights.add(row)
            scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
            scale.set_size_request(134, -1)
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
            else:
                scale.set_margin_end(60)
        self.controls["personalize"].bind_property(
            "active", self.discovery_row, "sensitive", GObject.BindingFlags.SYNC_CREATE
        )
        reset = Gtk.Button(label="Reset tuning to defaults", halign=Gtk.Align.CENTER)
        reset.connect("clicked", lambda *_: self._fill(DEFAULTS))
        box.append(reset)
        footer = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=4,
            margin_start=16,
            margin_end=16,
            margin_top=8,
            margin_bottom=8,
        )
        self.summary = Gtk.Label(xalign=0, wrap=True)
        self.summary.add_css_class("heading")
        footer.append(self.summary)
        self.preview = []
        for _ in range(3):
            label = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
            label.add_css_class("caption")
            footer.append(label)
            self.preview.append(label)
        toolbar.add_bottom_bar(footer)
        self._fill(self.draft.options)
        self.connect("close-request", self._closed)

    def _entry(self, group, key, title):
        row = Adw.EntryRow(title=title)
        row.get_delegate().set_max_length(1000)
        row.connect("notify::text", lambda row, _: self._set(key, row.get_text()))
        group.add(row)
        self.controls[key] = row
        return row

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
            if isinstance(control, Adw.EntryRow):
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
            (" · ".join(changes) or "Review the updated fields below.")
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
            error = "Select Read prompt to review the rules before applying."
        self.apply.set_sensitive(not error)
        ranked = (
            self.draft.rank([v for v in self.sample if self.draft.allows(v)]) if not error else []
        )
        message = f"Preview · {len(ranked)} of {len(self.sample)} videos match"
        if not self.sample:
            message = "Load Home to preview your ranking."
        elif not ranked:
            message = "No matches in this batch. Try broader filters."
        self.summary.set_label(error or message)
        for i, label in enumerate(self.preview):
            label.set_visible(i < len(ranked))
            if i < len(ranked):
                item = ranked[i]
                label.set_label(f"{i + 1}.  {item.title}  ·  {item.subtitle}")
        return GLib.SOURCE_REMOVE

    def _apply(self, *_):
        self._preview()
        if self.apply.get_sensitive():
            self.on_apply(self.draft.options)
            self.close()

    def _closed(self, *_):
        if self.pending:
            GLib.source_remove(self.pending)
            self.pending = 0
        return False
