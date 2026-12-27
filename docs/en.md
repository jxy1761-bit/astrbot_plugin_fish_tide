# Fish Tide

Fish Tide gives one AstrBot persona a local journal with mood, sleep, calendar, promises and a simulated budget. The WebUI includes a blue fish mascot. Controls and model instructions are in Chinese.

## Set up

Use AstrBot 4.30.5 or a later 4.x version. Install the repository or release ZIP in the plugin manager. Send `/sid` in an administrator's direct chat, open the plugin configuration, select that private session and its actual persona, then enable Tide. The sender ID must match the last segment of the FriendMessage session. Open the Tide extension page to review or edit the calendar.

All switches start off. Set both sleep times in HH:MM using UTC+8 or leave both empty. Mood baselines and response intensity can be adjusted independently. The chat context switch injects local cues into the selected conversation. Automatic analysis requires an explicitly selected chat provider and a matching final, single text message in the send hook. It cannot confirm that a person read the message.

## Optional services and privacy

The configured model may receive messages, recent context and promises. Proactive contact needs a separate provider and time window. World notifications, wake output, rest synchronization, reading the diary, sharing a dashboard or diary, shared notes and remote edits have separate permissions. Wake output can send messages even when periodic contact is disabled. See the [integration reference in Chinese](integrations.md).

For Fish Recall, select the same administrator and persona. Enable both integrations and enter `astrbot_plugin_fish_recall` in Tide and `astrbot_plugin_fish_tide` in Recall. Receipts are matched to the current conversation.

Local data lives in `data/plugin_data/astrbot_plugin_fish_tide/profiles/`. Settings and databases contain plaintext. Protect the dashboard and local files. Disable the plugin before backing up or deleting a profile. Do not attach real chat histories, databases or credentials to public issues.

[GNU AGPL v3](../LICENSE)
