from __future__ import annotations

import hashlib
import math
import os
import threading
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Graphene, Gsk, Gtk, Pango  # noqa: E402

from tubefin.models import MediaItem, MediaSection  # noqa: E402
from tubefin.recommendations import channel  # noqa: E402


def icon_label(label: str, icon_name: str) -> Gtk.Widget:
    content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    content.append(Gtk.Image.new_from_icon_name(icon_name))
    content.append(Gtk.Label(label=label, xalign=0))
    return content


def labeled_button(label: str, icon_name: str) -> Gtk.Button:
    button = Gtk.Button(child=icon_label(label, icon_name))
    button.add_css_class("labeled-action")
    button.set_hexpand(False)
    return button


class PlayerCollapse(Gtk.Widget):
    """Animate the last rendered video frame into the mini player's play button."""

    def __init__(self, source: Gtk.Widget, destination: Gtk.Widget) -> None:
        super().__init__(
            visible=False, can_target=False, overflow=Gtk.Overflow.HIDDEN,
            accessible_role=Gtk.AccessibleRole.PRESENTATION,
        )
        # Observe the video from the first paint. A new paintable created
        # during a pending redraw can have the right size but no image.
        self.source = Gtk.WidgetPaintable.new(source)
        self.destination = destination
        self.frame = None
        self.progress = 0.0
        self.animation = Adw.TimedAnimation.new(
            self, 0, 1, 280, Adw.CallbackAnimationTarget.new(self._advance)
        )
        self.animation.set_easing(Adw.Easing.EASE_IN_OUT_SINE)
        self.animation.connect("done", self._finished)

    def play(self) -> bool:
        video = self.source.get_widget()
        if not video.get_mapped() or not self.get_settings().props.gtk_enable_animations:
            return False
        ok, bounds = video.compute_bounds(self.get_parent())
        if not ok or bounds.get_width() <= 0 or bounds.get_y() + bounds.get_height() <= 0:
            return False
        # Keep the existing render node. Never read video pixels back from the GPU
        # or reparent the live GLArea during a page change.
        frame = self.source.get_current_image()
        if frame.get_intrinsic_width() <= 0 or frame.get_intrinsic_height() <= 0:
            return False
        self.start_bounds = bounds
        self.frame = frame
        self.set_visible(True)
        self.animation.play()
        return True

    def cancel(self) -> None:
        if self.frame is not None:
            self.animation.skip()

    def _finished(self, _animation: Adw.Animation) -> None:
        self.set_visible(False)
        self.frame = None

    def _advance(self, progress: float) -> None:
        self.progress = progress
        self.queue_draw()

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        if self.frame is None:
            return
        # The mini player first gets allocated after the page changes.
        ok, end = self.destination.compute_bounds(self)
        if not ok:
            return
        start = self.start_bounds
        t = self.progress
        end_height = end.get_width() * start.get_height() / start.get_width()
        end_y = end.get_y() + (end.get_height() - end_height) / 2
        width = (1 - t) * start.get_width() + t * end.get_width()
        height = (1 - t) * start.get_height() + t * end_height
        x = (1 - t) * start.get_x() + t * end.get_x()
        y = (1 - t) * start.get_y() + t * end_y
        snapshot.save()
        snapshot.translate(Graphene.Point().init(x, y))
        snapshot.push_opacity(min(1, (1 - t) * 4))
        clip = Gsk.RoundedRect()
        clip.init_from_rect(Graphene.Rect().init(0, 0, width, height), min(12, t * 48))
        snapshot.push_rounded_clip(clip)
        self.frame.snapshot(snapshot, width, height)
        snapshot.pop()
        snapshot.pop()
        snapshot.restore()


class ThumbnailLoader:
    def __init__(self) -> None:
        cache_root = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        self.directory = cache_root / "tubefin" / "thumbnails"
        self._callbacks: dict[str, list[Callable[[Path | None], None]]] = {}
        self._lock = threading.Lock()
        self._shutdown = False

    def load(self, url: str, callback: Callable[[Path | None], None]) -> None:
        if self._shutdown:
            GLib.idle_add(callback, None)
            return
        if url.startswith("//"):
            url = f"https:{url}"
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme == "file":
            path = Path(urllib.request.url2pathname(parsed.path))
            GLib.idle_add(callback, path if path.is_file() else None)
            return
        local_path = Path(url)
        if not parsed.scheme and local_path.is_file():
            GLib.idle_add(callback, local_path)
            return
        cache_path = self.directory / hashlib.sha256(url.encode()).hexdigest()
        if cache_path.exists():
            GLib.idle_add(callback, cache_path)
            return

        with self._lock:
            callbacks = self._callbacks.setdefault(url, [])
            callbacks.append(callback)
            if len(callbacks) > 1:
                return

        threading.Thread(
            target=self._download,
            args=(url, cache_path),
            daemon=True,
            name="thumbnail-loader",
        ).start()

    def _download(self, url: str, cache_path: Path) -> None:
        result: Path | None = None
        temp_path = cache_path.with_suffix(".part")
        try:
            if self._shutdown:
                return
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            request = urllib.request.Request(
                url,
                headers={
                    "Accept": "image/jpeg,image/png,*/*",
                    "User-Agent": "Mozilla/5.0 TubeFin/0.1",
                },
            )
            with urllib.request.urlopen(request, timeout=20) as response:
                contents = response.read(8 * 1024 * 1024)
            if self._shutdown:
                return
            temp_path.write_bytes(contents)
            temp_path.replace(cache_path)
            result = cache_path
        except (OSError, urllib.error.URLError, TimeoutError):
            with suppress(FileNotFoundError):
                temp_path.unlink()

        with self._lock:
            callbacks = self._callbacks.pop(url, [])
        for callback in callbacks:
            GLib.idle_add(callback, result)

    def shutdown(self) -> None:
        self._shutdown = True
        with self._lock:
            self._callbacks.clear()


class MediaCard(Gtk.Box):
    CONTENT_WIDTH = 251
    CONTENT_HEIGHT = 214

    def __init__(
        self,
        item: MediaItem,
        thumbnail_loader: ThumbnailLoader,
        on_activate: Callable[[MediaItem], None],
        on_queue: Callable[[MediaItem], None] | None = None,
        on_queue_next: Callable[[MediaItem], None] | None = None,
        on_save: Callable[[MediaItem], None] | None = None,
        on_watch_later: Callable[[MediaItem], None] | None = None,
        avatar_resolver: Callable[[str], str | None] | None = None,
        on_download: Callable[[MediaItem], None] | None = None,
        on_remove: Callable[[MediaItem], None] | None = None,
        on_dismiss: Callable[[MediaItem], None] | None = None,
        show_channel: bool = True,
        expand: bool = False,
        on_mark_watched: Callable[[MediaItem], None] | None = None,
        on_share: Callable[[MediaItem], None] | None = None,
        on_preview: Callable[[MediaItem], None] | None = None,
        show_date: bool = True,
        on_block_channel: Callable[[MediaItem], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.item = item
        self.add_css_class("media-card")
        self.set_hexpand(expand)
        self.set_valign(Gtk.Align.START)
        # Together with the 10px card padding this is an exact 271x235 tile.
        self.set_size_request(self.CONTENT_WIDTH, self.CONTENT_HEIGHT)
        self.set_overflow(Gtk.Overflow.HIDDEN)
        self.set_tooltip_text(item.title)
        preview_source = 0

        def preview() -> bool:
            nonlocal preview_source
            preview_source = 0
            if on_preview:
                on_preview(item)
            return GLib.SOURCE_REMOVE

        def schedule_preview(*_args: object) -> None:
            nonlocal preview_source
            if not preview_source:
                preview_source = GLib.timeout_add(600, preview)

        def cancel_preview(*_args: object) -> None:
            nonlocal preview_source
            if preview_source:
                GLib.source_remove(preview_source)
                preview_source = 0

        def activate(*_args: object) -> None:
            cancel_preview()
            on_activate(item)

        if item.playable and on_preview:
            motion = Gtk.EventControllerMotion()
            motion.connect("enter", schedule_preview)
            motion.connect("leave", cancel_preview)
            self.add_controller(motion)
            focus = Gtk.EventControllerFocus()
            focus.connect("enter", schedule_preview)
            focus.connect("leave", cancel_preview)
            self.add_controller(focus)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        content.set_size_request(self.CONTENT_WIDTH, self.CONTENT_HEIGHT)
        content.set_overflow(Gtk.Overflow.HIDDEN)

        media_overlay = Gtk.Overlay()
        media_overlay.add_css_class("thumbnail")
        media_overlay.set_size_request(251, 141)
        media_overlay.set_overflow(Gtk.Overflow.HIDDEN)

        aspect_frame = Gtk.AspectFrame(ratio=16 / 9, obey_child=False)
        aspect_frame.set_hexpand(True)
        aspect_frame.set_child(media_overlay)

        fallback = Gtk.Image.new_from_icon_name(self._fallback_icon(item))
        fallback.set_pixel_size(42)
        fallback.add_css_class("dim-label")
        media_overlay.set_child(fallback)

        picture = Gtk.Picture()
        picture.set_content_fit(Gtk.ContentFit.COVER)
        picture.set_hexpand(True)
        picture.set_vexpand(True)
        picture.set_can_shrink(True)
        picture.set_visible(False)
        media_overlay.add_overlay(picture)

        published, estimated = (
            item.publication_badge if show_date and item.playable else ("", False)
        )
        duration = item.duration_label
        if published or duration:
            badges = Gtk.Box(spacing=8, valign=Gtk.Align.END)
            badges.set_margin_start(8)
            badges.set_margin_end(8)
            badges.set_margin_bottom(8)
            if published:
                date_badge = Gtk.Label(
                    label=published, halign=Gtk.Align.START, hexpand=True,
                    ellipsize=Pango.EllipsizeMode.END,
                )
                date_badge.add_css_class("thumbnail-badge")
                date_badge.set_tooltip_text(
                    "Estimated publication date" if estimated else "Release date"
                )
                badges.append(date_badge)
            if duration:
                length = Gtk.Label(label=duration, halign=Gtk.Align.END, hexpand=not published)
                length.add_css_class("thumbnail-badge")
                badges.append(length)
            media_overlay.add_overlay(badges)

        labels_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=9)
        labels_row.set_size_request(251, 63)
        labels_row.set_overflow(Gtk.Overflow.HIDDEN)
        avatar_frame = Gtk.Overlay(width_request=36, height_request=36)
        avatar_frame.set_size_request(36, 36)
        avatar_frame.set_halign(Gtk.Align.START)
        avatar_frame.set_valign(Gtk.Align.CENTER)
        avatar_frame.set_overflow(Gtk.Overflow.HIDDEN)
        avatar_frame.add_css_class("channel-avatar")
        avatar_fallback = Gtk.Image.new_from_icon_name("avatar-default-symbolic")
        avatar_fallback.set_pixel_size(20)
        avatar_fallback.add_css_class("dim-label")
        avatar_frame.set_child(avatar_fallback)
        avatar = Gtk.Picture(width_request=36, height_request=36)
        avatar.set_content_fit(Gtk.ContentFit.COVER)
        avatar.set_hexpand(True)
        avatar.set_vexpand(True)
        avatar.set_visible(False)
        avatar_frame.add_overlay(avatar)
        if show_channel and item.source == "youtube":
            channel_url = str(item.payload.get("channel_url") or "")
            if channel_url:
                channel_button = Gtk.Button(child=avatar_frame)
                channel_button.add_css_class("flat")
                channel_button.add_css_class("channel-avatar-button")
                channel_button.set_valign(Gtk.Align.CENTER)
                channel_button.set_tooltip_text(f"Open {item.subtitle or 'channel'}")
                channel_button.connect(
                    "clicked",
                    lambda *_: on_activate(
                        MediaItem(
                            id=str(item.payload.get("channel_id") or channel_url),
                            title=item.subtitle or "Channel",
                            source="youtube-channel",
                            playable=False,
                            payload={"channel_url": channel_url},
                        )
                    ),
                )
                labels_row.append(channel_button)
            else:
                labels_row.append(avatar_frame)
        labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3, hexpand=True)
        labels.set_margin_start(2)
        labels.set_margin_end(2)
        labels.set_valign(Gtk.Align.CENTER)

        title = Gtk.Label(label=item.title, xalign=0)
        title.add_css_class("media-title")
        title.set_ellipsize(Pango.EllipsizeMode.END)
        title.set_lines(2)
        title.set_wrap(True)
        title.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        title.set_max_width_chars(15)
        labels.append(title)

        if show_channel and item.subtitle and item.subtitle != published:
            subtitle = Gtk.Label(label=item.subtitle, xalign=0)
            subtitle.add_css_class("caption")
            subtitle.add_css_class("dim-label")
            subtitle.set_ellipsize(Pango.EllipsizeMode.END)
            subtitle.set_max_width_chars(15)
            labels.append(subtitle)

        thumbnail_button = Gtk.Button(child=aspect_frame)
        thumbnail_button.add_css_class("flat")
        thumbnail_button.add_css_class("media-card-target")
        thumbnail_button.connect("clicked", activate)
        content.append(thumbnail_button)
        title_button = Gtk.Button(child=labels, hexpand=True)
        title_button.add_css_class("flat")
        title_button.add_css_class("media-card-target")
        title_button.connect("clicked", activate)
        labels_row.append(title_button)
        if any(
            (
                on_queue,
                on_queue_next,
                on_save,
                on_watch_later,
                on_download,
                on_remove,
                on_dismiss,
                on_mark_watched,
                on_share,
            )
        ):
            actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            actions.set_margin_top(8)
            actions.set_margin_bottom(8)
            actions.set_margin_start(8)
            actions.set_margin_end(8)
            menu_stack = Gtk.Stack()
            menu_stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
            menu_stack.set_transition_duration(180)
            menu_stack.add_named(actions, "actions")
            queue_actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            queue_actions.set_margin_top(8)
            queue_actions.set_margin_bottom(8)
            queue_actions.set_margin_start(8)
            queue_actions.set_margin_end(8)
            queue_back = labeled_button("Back", "go-previous-symbolic")
            queue_back.add_css_class("flat")
            queue_back.connect(
                "clicked", lambda *_: menu_stack.set_visible_child_name("actions")
            )
            queue_actions.append(queue_back)
            popover = Gtk.Popover(child=menu_stack)

            def choose(callback: Callable[[MediaItem], None]) -> None:
                popover.popdown()
                callback(item)

            if item.playable and on_queue_next:
                play_next = labeled_button("Play next", "go-next-symbolic")
                play_next.add_css_class("flat")
                play_next.connect("clicked", lambda *_: choose(on_queue_next))
                queue_actions.append(play_next)
            if item.playable and on_queue:
                queue_end = labeled_button("Add to the end", "list-add-symbolic")
                queue_end.add_css_class("flat")
                queue_end.connect("clicked", lambda *_: choose(on_queue))
                queue_actions.append(queue_end)
            menu_stack.add_named(queue_actions, "queue")
            if item.playable and (on_queue or on_queue_next):
                add_to_queue = labeled_button("Add to queue", "list-add-symbolic")
                add_to_queue.add_css_class("flat")
                add_to_queue.connect(
                    "clicked", lambda *_: menu_stack.set_visible_child_name("queue")
                )
                actions.append(add_to_queue)
            if item.playable and on_save:
                save = labeled_button("Save", "list-add-symbolic")
                save.add_css_class("flat")
                save.connect("clicked", lambda *_: choose(on_save))
                actions.append(save)
            if item.playable and on_watch_later:
                later = labeled_button("Watch later", "alarm-symbolic")
                later.add_css_class("flat")
                later.connect("clicked", lambda *_: choose(on_watch_later))
                actions.append(later)
            if item.playable and on_mark_watched:
                watched = labeled_button("Mark as watched", "object-select-symbolic")
                watched.add_css_class("flat")
                watched.connect("clicked", lambda *_: choose(on_mark_watched))
                actions.append(watched)
            if item.playable and on_share:
                share = labeled_button("Copy share link", "send-to-symbolic")
                share.add_css_class("flat")
                share.connect("clicked", lambda *_: choose(on_share))
                actions.append(share)
            if item.playable and on_download and item.source in {"youtube", "jellyfin"}:
                download = labeled_button("Download", "folder-download-symbolic")
                download.add_css_class("flat")
                download.connect("clicked", lambda *_: choose(on_download))
                actions.append(download)
            if on_dismiss and item.payload.get("recommendation"):
                dismiss = labeled_button("Not interested", "edit-delete-symbolic")
                dismiss.add_css_class("flat")
                dismiss.connect("clicked", lambda *_: choose(on_dismiss))
                actions.append(dismiss)
                if on_block_channel and channel(item):
                    block = labeled_button("Don’t recommend channel", "action-unavailable-symbolic")
                    block.add_css_class("flat")
                    block.connect("clicked", lambda *_: choose(on_block_channel))
                    actions.append(block)
            if on_remove:
                remove = labeled_button("Remove download", "user-trash-symbolic")
                remove.add_css_class("flat")
                remove.connect("clicked", lambda *_: choose(on_remove))
                actions.append(remove)
            action_button = Gtk.MenuButton(
                icon_name="view-more-symbolic",
                tooltip_text="More actions",
                popover=popover,
            )
            self.actions_button = action_button
            popover.connect(
                "closed", lambda *_: menu_stack.set_visible_child_name("actions")
            )
            action_button.add_css_class("flat")
            action_button.set_valign(Gtk.Align.CENTER)
            labels_row.append(action_button)
        content.append(labels_row)
        self.append(content)

        if item.thumbnail_url:
            thumbnail_loader.load(
                item.thumbnail_url,
                lambda path: self._set_picture(picture, path),
            )
        avatar_url = item.payload.get("channel_avatar_url")
        if show_channel and avatar_url:
            thumbnail_loader.load(
                str(avatar_url),
                lambda path: self._set_picture(avatar, path),
            )
        elif show_channel and avatar_resolver and item.payload.get("channel_url"):
            threading.Thread(
                target=self._resolve_avatar,
                args=(avatar_resolver, str(item.payload["channel_url"]), thumbnail_loader, avatar),
                daemon=True,
                name="channel-avatar-resolver",
            ).start()

    def do_measure(
        self, orientation: Gtk.Orientation, _for_size: int
    ) -> tuple[int, int, int, int]:
        size = (
            self.CONTENT_WIDTH
            if orientation == Gtk.Orientation.HORIZONTAL
            else self.CONTENT_HEIGHT
        )
        return size, size, -1, -1

    @classmethod
    def _resolve_avatar(
        cls,
        resolver: Callable[[str], str | None],
        channel_url: str,
        thumbnail_loader: ThumbnailLoader,
        picture: Gtk.Picture,
    ) -> None:
        try:
            avatar_url = resolver(channel_url)
        except Exception:
            return
        if avatar_url:
            thumbnail_loader.load(avatar_url, lambda path: cls._set_picture(picture, path))

    @staticmethod
    def _set_picture(picture: Gtk.Picture, path: Path | None) -> bool:
        if path:
            picture.set_filename(str(path))
            picture.set_visible(True)
        return GLib.SOURCE_REMOVE

    @staticmethod
    def _fallback_icon(item: MediaItem) -> str:
        if not item.playable:
            return "folder-symbolic"
        if item.kind == "Audio":
            return "audio-x-generic-symbolic"
        return "video-x-generic-symbolic"


class MediaGrid(Gtk.Box):
    def __init__(
        self,
        thumbnail_loader: ThumbnailLoader,
        on_activate: Callable[[MediaItem], None],
        on_queue: Callable[[MediaItem], None] | None = None,
        on_preview: Callable[[MediaItem], None] | None = None,
        on_queue_next: Callable[[MediaItem], None] | None = None,
        on_save: Callable[[MediaItem], None] | None = None,
        on_watch_later: Callable[[MediaItem], None] | None = None,
        avatar_resolver: Callable[[str], str | None] | None = None,
        on_download: Callable[[MediaItem], None] | None = None,
        on_remove: Callable[[MediaItem], None] | None = None,
        on_dismiss: Callable[[MediaItem], None] | None = None,
        show_channel: bool = True,
        on_mark_watched: Callable[[MediaItem], None] | None = None,
        on_share: Callable[[MediaItem], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.thumbnail_loader = thumbnail_loader
        self.on_activate = on_activate
        self.on_queue = on_queue
        self.on_preview = on_preview
        self.on_queue_next = on_queue_next
        self.on_save = on_save
        self.on_watch_later = on_watch_later
        self.avatar_resolver = avatar_resolver
        self.on_download = on_download
        self.on_remove = on_remove
        self.on_dismiss = on_dismiss
        self.show_channel = show_channel
        self.on_mark_watched = on_mark_watched
        self.on_share = on_share

        self.status = Adw.StatusPage()
        self.status.set_vexpand(True)
        self.append(self.status)

        self.spinner = Gtk.Spinner(spinning=True)
        self.status.set_child(self.spinner)

        self.scroller = Gtk.ScrolledWindow()
        self.scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroller.set_vexpand(True)
        self.scroller.set_visible(False)
        self.append(self.scroller)

        clamp = Adw.Clamp(maximum_size=2400, tightening_threshold=1600)
        clamp.set_margin_top(22)
        clamp.set_margin_bottom(32)
        clamp.set_margin_start(22)
        clamp.set_margin_end(22)
        self.scroller.set_child(clamp)

        self.flow = Gtk.FlowBox()
        self.flow.add_css_class("media-grid")
        self.flow.set_halign(Gtk.Align.FILL)
        self.flow.set_valign(Gtk.Align.START)
        self.flow.set_hexpand(True)
        self.flow.set_homogeneous(True)
        self.flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self.flow.set_min_children_per_line(1)
        self.flow.set_max_children_per_line(20)
        self.flow.set_column_spacing(10)
        self.flow.set_row_spacing(14)
        self.grid_clamp = clamp
        clamp.set_child(self.flow)

    def enable_paging(self, load_more: Callable, scrolled: Callable) -> None:
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.grid_clamp.set_child(None)
        content.append(self.flow)
        self.more = Gtk.Button(label="Load more", halign=Gtk.Align.CENTER, visible=False)
        self.more.connect("clicked", lambda *_: load_more())
        content.append(self.more)
        self.grid_clamp.set_child(content)
        adjustment = self.scroller.get_vadjustment()
        adjustment.connect("value-changed", scrolled)
        # A large viewport can fit the first page without any scrolling.
        # Wait until allocation finishes before checking the new bottom.
        self.pending_page_check = False

        def check():
            self.pending_page_check = False
            if self.scroller.get_mapped() and self.more.get_sensitive():
                scrolled(adjustment)
            return GLib.SOURCE_REMOVE

        def schedule(*_):
            if not self.pending_page_check:
                self.pending_page_check = True
                GLib.idle_add(check)

        adjustment.connect("changed", schedule)
        self.scroller.connect("map", schedule)

    def paging_status(self, more: bool, *, loading=False, failed=False) -> None:
        self.more.set_visible(more)
        self.more.set_sensitive(not loading)
        self.more.set_label("Loading…" if loading else "Try again" if failed else "Load more")

    def set_loading(self, title: str = "Loading…") -> None:
        self.status.set_icon_name("content-loading-symbolic")
        self.status.set_title(title)
        self.status.set_description("")
        self.status.set_child(self.spinner)
        self.spinner.start()
        self.status.set_visible(True)
        self.scroller.set_visible(False)

    def set_status(
        self,
        icon: str,
        title: str,
        description: str,
        action: Gtk.Widget | None = None,
    ) -> None:
        self.spinner.stop()
        self.status.set_icon_name(icon)
        self.status.set_title(title)
        self.status.set_description(description)
        self.status.set_child(action)
        self.status.set_visible(True)
        self.scroller.set_visible(False)

    def set_items(self, items: list[MediaItem]) -> None:
        child = self.flow.get_first_child()
        while child:
            following = child.get_next_sibling()
            self.flow.remove(child)
            child = following
        for index, item in enumerate(items):
            self.flow.append(
                MediaCard(
                    item,
                    self.thumbnail_loader,
                    self.on_activate,
                    self.on_queue,
                    self.on_queue_next,
                    self.on_save,
                    self.on_watch_later,
                    self.avatar_resolver,
                    self.on_download,
                    self.on_remove,
                    self.on_dismiss,
                    self.show_channel,
                    True,
                    self.on_mark_watched,
                    self.on_share,
                    self.on_preview,
                )
            )
            if index < 4 and item.playable and self.on_preview:
                self.on_preview(item)
        self.status.set_visible(False)
        self.scroller.set_visible(True)

    def append_items(self, items: list[MediaItem]) -> None:
        for item in items:
            self.flow.append(
                MediaCard(
                    item,
                    self.thumbnail_loader,
                    self.on_activate,
                    self.on_queue,
                    self.on_queue_next,
                    self.on_save,
                    self.on_watch_later,
                    self.avatar_resolver,
                    self.on_download,
                    self.on_remove,
                    self.on_dismiss,
                    self.show_channel,
                    True,
                    self.on_mark_watched,
                    self.on_share,
                    self.on_preview,
                )
            )

    def scroll_to_item(self, index: int) -> None:
        def scroll() -> bool:
            child = self.flow.get_child_at_index(index)
            if not child:
                return GLib.SOURCE_REMOVE
            adjustment = self.scroller.get_vadjustment()
            allocation = child.get_allocation()
            target = max(
                adjustment.get_lower(),
                min(
                    float(allocation.y),
                    adjustment.get_upper() - adjustment.get_page_size(),
                ),
            )
            adjustment.set_value(target)
            child.grab_focus()
            return GLib.SOURCE_REMOVE

        GLib.idle_add(scroll)


class SectionShelf(Gtk.Box):
    def __init__(
        self,
        section: MediaSection,
        thumbnail_loader: ThumbnailLoader,
        on_activate: Callable[[MediaItem], None],
        on_queue: Callable[[MediaItem], None] | None = None,
        on_queue_next: Callable[[MediaItem], None] | None = None,
        on_save: Callable[[MediaItem], None] | None = None,
        on_watch_later: Callable[[MediaItem], None] | None = None,
        *,
        horizontal: bool = False,
        avatar_resolver: Callable[[str], str | None] | None = None,
        on_download: Callable[[MediaItem], None] | None = None,
        on_remove: Callable[[MediaItem], None] | None = None,
        on_dismiss: Callable[[MediaItem], None] | None = None,
        on_block_channel: Callable[[MediaItem], None] | None = None,
        expand_cards: bool = False,
        show_dates: bool = True,
        on_mark_watched: Callable[[MediaItem], None] | None = None,
        on_share: Callable[[MediaItem], None] | None = None,
        on_preview: Callable[[MediaItem], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.thumbnail_loader = thumbnail_loader
        self.on_activate = on_activate
        self.on_queue = on_queue
        self.on_queue_next = on_queue_next
        self.on_save = on_save
        self.on_watch_later = on_watch_later
        self.avatar_resolver = avatar_resolver
        self.on_download = on_download
        self.on_remove = on_remove
        self.on_dismiss = on_dismiss
        self.on_block_channel = on_block_channel
        self.expand_cards = expand_cards
        self.show_dates = show_dates
        self.on_mark_watched = on_mark_watched
        self.on_share = on_share
        self.on_preview = on_preview
        self.flow: Gtk.FlowBox | None = None
        self.row: Gtk.Box | None = None
        self.content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.revealer = Gtk.Revealer()
        self.revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.revealer.set_transition_duration(180)
        self.revealer.set_reveal_child(True)
        self.revealer.set_child(self.content_box)
        self.collapsed = False
        self.heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        if section.title:
            heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            title = Gtk.Label(label=section.title, xalign=0, hexpand=True)
            title.add_css_class("title-2")
            title.set_ellipsize(Pango.EllipsizeMode.END)
            heading.append(title)
            self.collapse_icon = Gtk.Image.new_from_icon_name("pan-down-symbolic")
            heading.append(self.collapse_icon)
            toggle = Gtk.Button(child=heading, hexpand=True)
            toggle.add_css_class("flat")
            toggle.add_css_class("section-heading")
            toggle.set_tooltip_text("Collapse section")
            toggle.connect("clicked", self._toggle_collapsed)
            self.heading.append(toggle)
            self.append(self.heading)
        self.append(self.revealer)

        if horizontal:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
            row.set_halign(Gtk.Align.CENTER)
            self.row = row
            self.append_items(section.items)
            scroller = Gtk.ScrolledWindow()
            scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
            scroller.set_propagate_natural_height(True)
            scroller.set_child(row)
            self.content_box.append(scroller)
            return

        flow = Gtk.FlowBox()
        self.flow = flow
        flow.add_css_class("media-grid")
        flow.set_halign(Gtk.Align.FILL if expand_cards else Gtk.Align.START)
        flow.set_hexpand(True)
        flow.set_homogeneous(True)
        flow.set_selection_mode(Gtk.SelectionMode.NONE)
        flow.set_min_children_per_line(1)
        flow.set_max_children_per_line(20)
        flow.set_column_spacing(10)
        flow.set_row_spacing(14)
        self.append_items(section.items)
        self.content_box.append(flow)

    def _toggle_collapsed(self, button: Gtk.Button) -> None:
        expanded = not self.revealer.get_reveal_child()
        self.collapsed = not expanded
        self.revealer.set_reveal_child(expanded)
        self.collapse_icon.set_from_icon_name(
            "pan-down-symbolic" if expanded else "pan-end-symbolic"
        )
        button.set_tooltip_text("Collapse section" if expanded else "Expand section")

    def set_heading_visible(self, visible: bool) -> None:
        self.heading.set_visible(visible)
        # A lone section has no toggle, so always show its contents. Restore
        # the user's temporary collapse choice when the heading returns.
        self.revealer.set_reveal_child(not visible or not self.collapsed)

    def has_items(self) -> bool:
        target = self.flow or self.row
        return target is not None and target.get_first_child() is not None

    def _card(self, item: MediaItem) -> MediaCard:
        return MediaCard(
            item,
            self.thumbnail_loader,
            self.on_activate,
            self.on_queue,
            self.on_queue_next,
            self.on_save,
            self.on_watch_later,
            self.avatar_resolver,
            self.on_download,
            self.on_remove,
            self.on_dismiss,
            True,
            self.expand_cards,
            self.on_mark_watched,
            self.on_share,
            self.on_preview,
            show_date=self.show_dates,
            on_block_channel=self.on_block_channel,
        )

    def append_items(self, items: list[MediaItem]) -> None:
        target = self.flow or self.row
        if target is None:
            return
        for item in items:
            target.append(self._card(item))

    def remove_item(self, item_id: str) -> None:
        target = self.flow or self.row
        if target is None:
            return
        child = target.get_first_child()
        while child:
            following = child.get_next_sibling()
            card = child.get_child() if isinstance(child, Gtk.FlowBoxChild) else child
            if isinstance(card, MediaCard) and card.item.id == item_id:
                target.remove(child)
                return
            child = following

    def cards(self) -> list[MediaCard]:
        target = self.flow or self.row
        if target is None:
            return []
        cards: list[MediaCard] = []
        child = target.get_first_child()
        while child:
            card = (
                child.get_child()
                if isinstance(child, Gtk.FlowBoxChild)
                else child
            )
            if isinstance(card, MediaCard):
                cards.append(card)
            child = child.get_next_sibling()
        return cards


class RecommendationShelf(SectionShelf):
    """Retain feed metadata, but instantiate only three viewports of media cards."""

    def __init__(self, *args, **kwargs) -> None:
        self.items: list[MediaItem] = []
        self.window_range = (-1, -1)
        self.columns = 0
        self.row_height = 248
        self.viewport_width = 0
        self.visible_range = (0, 0)
        self.scroll_anchor: tuple[int, float] | None = None
        self.restore_after_layout = False
        self.scroller = None
        super().__init__(*args, **kwargs)
        self.top_space = Gtk.Box()
        self.bottom_space = Gtk.Box()
        self.content_box.remove(self.flow)
        self.content_box.append(self.top_space)
        self.content_box.append(self.flow)
        self.content_box.append(self.bottom_space)

    def append_items(self, items: list[MediaItem]) -> None:
        self.items.extend(items)

    def has_items(self) -> bool:
        return bool(self.items)

    def remove_item(self, item_id: str) -> None:
        self.items = [item for item in self.items if item.id != item_id]
        self.window_range = (-1, -1)
        super().remove_item(item_id)
        if self.scroller is not None:
            self.update_window(self.scroller)

    def retain_items(self, items: list[MediaItem]) -> None:
        # Removing the focused menu makes GtkFlowBox select its first child,
        # which is a full viewport above the visible rows in this virtual grid.
        cards = self.cards()
        keep = {item.id for item in items}
        focus = self.get_root().get_focus() if self.get_root() else None
        for index, card in enumerate(cards):
            if card.item.id in keep or not focus or not focus.is_ancestor(card):
                continue
            neighbors = cards[index + 1:] + cards[:index][::-1]
            target = next((c for c in neighbors if c.item.id in keep), None)
            viewport = self.scroller.get_child() if self.scroller else None
            if isinstance(viewport, Gtk.Viewport):
                tracking = viewport.get_scroll_to_focus()
                viewport.set_scroll_to_focus(False)
            if target:
                target.actions_button.grab_focus()
            else:
                self.get_root().set_focus(None)
            if isinstance(viewport, Gtk.Viewport):
                viewport.set_scroll_to_focus(tracking)
            break
        self.items = items.copy()
        self.window_range = (-1, -1)
        self.visible_range = (0, 0)

    def update_window(self, scroller: Gtk.ScrolledWindow) -> None:
        self.scroller = scroller
        if not self.get_mapped() or self.content_box.get_width() <= 0:
            return
        viewport_widget = scroller.get_child()
        content = (
            viewport_widget.get_child()
            if isinstance(viewport_widget, Gtk.Viewport)
            else viewport_widget
        )
        ok, bounds = self.content_box.compute_bounds(content)
        if not ok:
            return
        viewport = max(1, scroller.get_height())
        width = max(1, self.content_box.get_width())
        columns = max(1, min(20, (width + 10) // 281))
        adjustment = scroller.get_vadjustment()
        top = bounds.get_y()
        y = max(0, adjustment.get_value() - top)
        # Keep the first visible video in view as the rows reflow. Collapsing
        # navigation can also move keyboard focus to the start of the feed.
        if self.scroll_anchor and (
            self.restore_after_layout or width != self.viewport_width and adjustment.get_value() > 0
        ):
            index, offset = self.scroll_anchor
            y = index // columns * self.row_height + offset
            # A narrower grid may need a taller scroll range than GTK has
            # allocated yet. Its adjustment emits "changed" after layout.
            self.restore_after_layout = (
                columns < self.columns and top + y > adjustment.get_upper() - viewport
            )
            if not self.restore_after_layout:
                adjustment.set_value(top + y)
        else:
            row, offset = divmod(y, self.row_height)
            self.scroll_anchor = (int(row) * columns, offset) if y > 0 else None
        self.viewport_width = width
        offset_y = adjustment.get_value() - top
        self.visible_range = (
            max(0, math.floor(offset_y / self.row_height)) * columns,
            max(0, math.ceil((offset_y + viewport) / self.row_height)) * columns,
        )
        rows = math.ceil(len(self.items) / columns)
        first_row = min(rows, max(0, math.floor((y - viewport) / self.row_height)))
        last_row = min(rows, math.ceil((y + 2 * viewport) / self.row_height))
        first, last = first_row * columns, min(len(self.items), last_row * columns)
        if (first, last) != self.window_range or columns != self.columns:
            wanted = {item.id for item in self.items[first:last]}
            current = {card.item.id: card for card in self.cards()}
            for key, card in current.items():
                if key not in wanted:
                    self.flow.remove(card.get_parent())
            for index, item in enumerate(self.items[first:last]):
                if item.id not in current:
                    self.flow.insert(self._card(item), index)
            # The current allocation limits the visible row, never the window's
            # minimum width. A tiled window must be able to lose columns again.
            self.flow.set_max_children_per_line(columns)
            self.window_range = (first, last)
            self.columns = columns
        card = self.flow.get_first_child()
        if card:
            self.row_height = card.measure(Gtk.Orientation.VERTICAL, -1)[1] + 14
        self.top_space.set_size_request(-1, first_row * self.row_height)
        self.bottom_space.set_size_request(-1, (rows - last_row) * self.row_height)
        self.flow.set_visible(first < last)
