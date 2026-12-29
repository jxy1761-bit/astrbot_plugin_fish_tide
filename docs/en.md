# Fish Tide

**[v1.2.0](https://github.com/jxy1761-bit/astrbot_plugin_fish_tide/releases/tag/v1.2.0) ships on GitHub only.** No releases are planned for January or February 2027. The DSH ports are experimental and have no long-term maintenance. Use the repository or the release ZIP with its SHA-256 checksum.

New options are off by default. Companion mode lets you pause automatic agreement changes, peer analysis, calendar cues and deadline pressure separately. External world mode adds optional manual polling, separate wake controls, peer notification coalescing, duplicate transaction protection, visitor and gift restrictions, and local interest and comfort observations. In the bound admin chat, use `/tide 兴趣` and reply within 15 minutes with `/tide 留意`, `/tide 稍后` or `/tide 少提`. Use `/tide 素材` for local diary material after enabling `world.event_diary`. This never creates a diary. Enable `world.event_recall` to index supported receipts in `world_memory.sqlite3`. World conversation excerpts also require `world.event_dialogue` and a verified peer number. With Recall linked, enable `tide.events` in Recall 1.1.0 to query this evidence. Turning a feature off preserves its local archive. To review agreements in either mode, enable both integrations, Tide's `memory.share_plans` and Recall's `tide.plans`. Only records explicitly tied to the current conversation qualify. Enable `mood.company` and post-delivery analysis for elapsed-time companionship cues. With `world.manual_wake` and a compatible MCP service, the bound administrator can send `/tide 叫醒` and then `/tide 确认叫醒` within 60 seconds to request a wake for the same verified home sleep episode.

Fish Tide gives one AstrBot persona a local journal with mood, sleep, calendar, and promises. The WebUI includes a blue fish mascot. Controls and model instructions are in Chinese.

**Companion mode (`纯陪伴`) is the default.** No game, external model or diary writer is required for manual use. The [Chinese README](../README.md) includes an Agent deployment checklist and examples for the management API.

## Set up

Use AstrBot 4.30.5 or a later 4.x version. Install [the repository](https://github.com/jxy1761-bit/astrbot_plugin_fish_tide) or a [release ZIP](https://github.com/jxy1761-bit/astrbot_plugin_fish_tide/releases/latest) after checking its SHA-256 file. Verify the instance, installed source and version before changing anything. Protect locally customized copies. Send `/sid` in an administrator's direct chat, open the plugin configuration, select that private session and its actual persona, then enable Tide. The sender ID must match the last segment of the FriendMessage session. Open the Tide extension page to review or edit the calendar.

All switches start off. Set both sleep times in HH:MM using UTC+8 or leave both empty. Mood baselines and response intensity can be adjusted independently. The chat context switch injects local cues into the selected conversation. Automatic analysis requires an explicitly selected chat provider and a matching final, single text message in the send hook. It cannot confirm that a person read the message.

An invalid or incomplete schedule disables only fixed sleep. Automatic context is attached as a temporary part of the current turn. The host can retain raw events. Without evidence an overdue companion promise stays pending review without a penalty, then expires after seven days.

## Mode changes and diary access

The two modes keep separate local archives including moods, calendar, promises and shared notes. Upgrades default to companion mode. Old mixed archives remain available in external world mode. To connect a compatible game select `外部世界` and provide the service URL, token, state route and notification route. Invalid settings prevent startup in that mode. Once connected, companion features remain available and the additional budget, gameplay observations, receipts, MCP tools, rest sync and wake output each require their corresponding integration or permission. Switching back stops Tide from using game observations and returning game receipts. Existing chat history and third-party data remain unchanged.

Diary reading is optional. Store one UTF-8 `YYYY-MM-DD.md` file per day (up to 1 MiB) inside a dedicated directory under `data/workspaces`. Enable read access and specify the relative directory in `companion.companion_diary_folder` or `journal.diary_folder` for the selected mode. Use different folders for the two modes. Tide does not create entries. Only configure an optional receipt tool for a writer that verifies its own writes. Pairing requires matching modes and a bridge that passes `mode` in both directions.

## Optional services and privacy

The configured model may receive messages, recent context and promises. Proactive contact needs a separate provider and time window. World notifications, wake output, rest synchronization, reading the diary, sharing a dashboard or diary, shared notes and remote edits have separate permissions. Wake output can send messages even when periodic contact is disabled. See the [integration reference in Chinese](integrations.md).

For Fish Recall, select the same administrator and persona. Enable both integrations and enter `astrbot_plugin_fish_recall` in Tide and `astrbot_plugin_fish_tide` in Recall. Review the new `memory` integration group after upgrading. Only external world mode supplies game receipts for the current conversation.

Local data lives in `data/plugin_data/astrbot_plugin_fish_tide/profiles/`. Settings and databases contain plaintext. Protect the dashboard and local files. For upgrades, disable the target plugin and back up the plugin folder, configuration and data together. Verify the active version and panel after reloading. For rollback, preserve new records before restoring the matching code and configuration. Do not attach real chat histories, databases or credentials to public issues.

[GNU AGPL v3](../LICENSE)
