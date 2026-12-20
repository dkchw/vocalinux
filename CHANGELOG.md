# Changelog

Release history for Vocalinux.

## Where to read notes

| Source | Contents |
|--------|----------|
| [GitHub Releases](https://github.com/VocaHQ/vocalinux/releases) | Canonical release notes per tag |
| [docs/UPDATE.md](docs/UPDATE.md) | Upgrade steps plus retained release notes for recent versions |
| [vocalinux.com/changelog](https://vocalinux.com/changelog) | Shorter website changelog |

## Current stable

**[v1.0.0](https://github.com/dkchw/vocalinux/releases/tag/v1.0.0)** (2026-12-20)

Major personal-fork release:
- **Soniox real-time streaming as the default zero-preload engine** (pure stdlib WebSocket client, zero local models preloaded or downloaded on startup).
- **Performance & lazy loading**: lazy-loaded Silero VAD, `numpy`, and `onnxruntime`; zero-import engine availability probing via `importlib.util.find_spec`; async audio device discovery; lazy Vulkan GPU probing; vectorized RFC 6455 WebSocket masking; debounced Settings text-entry persistence; idle backoff for disabled auto-pause monitor; hidden transcript buffer deferral and leak-free `Gtk.TextMark` handling.
- **Redesigned Settings UI**: `Speech Model` page opens first with the engine selector and Soniox/Remote API controls directly visible (no collapsed expander hunt), show/hide API key toggles, model presets, live `SONIOX_API_KEY` env indicator, dedicated `Live Subtitles` settings page, and cloud-engine notice on `Performance`.
- **Live Subtitles & Screen Recording**: ephemeral `--live-subtitles` mode, `--subtitle-mode` Studio with hot-swappable audio sources, and a detachable high-contrast dark-mode transcript side panel with filtering and `.txt`/`.srt`/`.vtt` export.
- **Upstream updater removed** and **Nix flake** packaging with `primeline/whisper-tiny-german` (`tiny.de`) and model deletion support.

### Previous upstream release: [v0.17.0](https://github.com/VocaHQ/vocalinux/releases/tag/v0.17.0) (2026-09-16)

Minor on the stable line: Faster Whisper and Parakeet local engines, Speech Model simple setup, first-run system language, Snap packaging with ydotool/`uinput` (GitHub `.snap` for sideload while Store review is pending), Flatpak bundles attached by the release workflow, and injection/settings/audio fixes (HDA analog mics at native layout, native GTK OS dark/light, English-only models no longer trap other languages).

See [docs/UPDATE.md](docs/UPDATE.md#whats-new-in-v0170) for the highlight table, or the [GitHub Release](https://github.com/VocaHQ/vocalinux/releases/tag/v0.17.0).

## Earlier versions

Browse tags on [GitHub Releases](https://github.com/VocaHQ/vocalinux/releases). Version history used for maintainer planning also appears in [docs/RELEASE_PROCESS.md](docs/RELEASE_PROCESS.md).

## Format

We follow [Semantic Versioning](https://semver.org/). Pre-releases use suffixes such as `-alpha`, `-beta`, and `-rc.N`. Maintainer release steps: [docs/RELEASE_PROCESS.md](docs/RELEASE_PROCESS.md).
