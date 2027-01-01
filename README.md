# AI Mechanic for Home Assistant

Finds problems in your Home Assistant, sends you a short Telegram message, and lets Claude fix them with your approval.

> **2 things today**
> 1. 🔧 "Hall lights" uses something that no longer exists. Fix it?
> 2. 🔋 Bathroom motion sensor needs a new or charged battery (4%).

- **Scans every day at 10:00** and stays quiet when there is nothing new. Scans run in Home Assistant and use none of your Claude limit.
- **Warns you right away** when a leak, smoke, gas or CO sensor goes offline.
- **Small fixes run by themselves:** reloading a stuck integration.
- **Everything else needs your tap** on Allow in Telegram.
- **Off limits:** locks, alarms, user accounts and deletions.

This is an early version. It isn't made or supported by Anthropic or Home Assistant.

## 1. Home Assistant

You need Home Assistant 2026.11 or later for the Marketplace.

1. In Telegram, send `/newbot` to [@BotFather](https://t.me/BotFather). Keep the token to yourself. Then send your new bot a message.
2. Get your own Telegram ID from [@userinfobot](https://t.me/userinfobot).
3. In Home Assistant, go to **Settings > Marketplace**, add `https://github.com/karst/ha-ai-mechanic` as a custom repository of the type integration, and install **AI Mechanic**. Restart Home Assistant.
4. Go to **Settings > Devices & services > Add integration > AI Mechanic**. Enter the token and your ID, and copy the key it shows.

Daily reports now work, even without Claude.

## 2. Claude on a Linux machine

This is for chatting and fixes. The machine has to be always on.

### Before you start
- [Claude Code](https://code.claude.com/docs/en/quickstart), signed in with your paid Claude plan
- [Bun](https://bun.sh)
- `tmux`, `curl` and `git` from your package manager

### Install
```bash
git clone https://github.com/karst/ha-ai-mechanic.git
cd ha-ai-mechanic/linux
./install.sh
```

### Connect Telegram
1. Run `claude` in your home folder and enter `/plugin install telegram@claude-plugins-official`. Choose the user scope, then exit.
2. Run `claude --channels plugin:telegram@claude-plugins-official` and send your bot a message. It replies with a code.
3. In Claude, enter `/telegram:access pair CODE` and then `/telegram:access policy allowlist`. Exit.
4. Run `~/ai-mechanic/run.sh` once, accept the questions it asks, and send your bot "scan". When it answers, exit.
5. Start it for good:
```bash
systemctl --user enable --now ai-mechanic.service ai-mechanic-heartbeat.timer ai-mechanic-refresh.timer ai-mechanic-update.timer ai-mechanic-jobs.timer
sudo loginctl enable-linger "$USER"
```

### Update
Both sides update themselves once GitHub's tests have passed:
- **Linux** checks every 15 minutes and waits until you haven't chatted for 10 minutes.
- **Home Assistant** checks every 30 minutes and switches to the new version without a restart. If that isn't possible, the old version keeps running and you get a message to restart when it suits you.

The two sides also compare versions every 5 minutes, and the one that is behind updates right away. If they still differ after two hours, you get a message with what to do.

This means that anyone who can change this repository can change what runs in your home. If you use this repository as someone else, consider turning it off: under **Configure** in Home Assistant, and with `AI_MECHANIC_AUTO_UPDATE=no` in `~/.config/ai-mechanic/env`.

To update by hand, use the Marketplace, and run this on the Linux machine:
```bash
cd ~/ha-ai-mechanic && git pull && linux/update.sh
```

## What to say
- **scan**: check everything now
- **more on 1**: explain a problem
- **fix 1**: Claude says what will change, and you tap Allow
- **show me the rest**: see more than the top five
- **ignore Google Maps batteries**: stop hearing about something
- **ignore the studio lights while the wall switch is off**: only hear about them when they should work
- **what do you ignore?**: see that list, and turn something back on
- **test the ice maker automation**: Claude switches the plug off and on again, after your tap on Allow, and checks what happened
- **add the air purifier to Alexa and Google**: share a device through Home Assistant Cloud, with the name you want to say
- **what can Alexa see?**: list what is shared
- **am I banned?**: see which addresses are banned after wrong logins, and lift one after your tap
- **calibrate the living room valve**: use a maintenance control the device offers in Home Assistant
- **tell me when the washing machine is done**: Claude makes an automation once, and Home Assistant messages you from then on without AI
- **what do you watch for me?**: see those automations, and remove one
- **which containers can be updated?**: see which images are newer in their registry, per project. The daily update says so too
- **are all my containers healthy?**: see what needs attention and what isn't monitored yet
- **restart jellyfin** or **update 00-infra**: control one container, or update a whole Compose project
- **pin jellyfin to 10.11.4** or **give syncthing 1g of memory**: change a safe setting in a compose file
- **add Syncthing to my docker monitor**: Claude edits the right YAML file
- **make a card with the living room temperature and lights**: see it in the Experiments dashboard first
- **make it a graph**: change that card
- **add the missing containers to my Resources dashboard**: Claude looks at what is there and shows an improved card first
- **put card 1 on my phone dashboard**: publish it, after your tap on Allow
- **make a Cleaning dashboard for card 3**: a new dashboard, without changing the ones you have
- **why hasn't my bed sensor triggered?**: look back up to 10 days, if Home Assistant records that sensor
- **why doesn't Bluetooth work?**: looks at the adapters, drivers, firmware and system log of your server, without changing anything
- **install Philips HomeID**: installs a custom integration after a backup and your tap, and gives you the link to set it up
- **install all updates**: one tap, one backup, and one message with what worked and what didn't
- **how far are the updates?**: see what is running, and where it hangs. **Stop the updates** starts no new ones
- **which devices can I still add?**: what Home Assistant has noticed on your network and Bluetooth, with an integration that may fit. The daily update mentions a new one once
- **any notifications?** or **dismiss the hOn ones**: read, search and clear the notifications in Home Assistant
- **what do you still need?**: see the requests for abilities Claude was missing. When it can't do something, it writes one that you can paste to whoever maintains this repository
- **update yourself**: update both halves of AI Mechanic now, instead of waiting for a quiet moment
- **what's new?**: see what changed in AI Mechanic
- **start fresh**: begin a new chat right away, for example to use new abilities after an update. The notes are kept
- **restart**: restart Home Assistant after a check
- **undo**: put the last automation change back, or take the last new automation or published card away

## Safety
- Claude gets its own key, which only opens the AI Mechanic tools. It has no Home Assistant login, and can't use the terminal on your Linux machine. The only files it can open without asking are the photos and files you send it in Telegram, and your keys are blocked.
- Home Assistant enforces the off-limits list, whatever Claude tries. It refuses to change any automation that involves a lock or alarm, so fix those by hand.
- For the container overview, Home Assistant uses the Docker access that you already gave to Monitor Docker. Claude only gets names, projects, images, state, health, restarts and uptime. Commands, environment variables, labels, mounts and logs are never passed on.
- Looking for newer images downloads nothing. Registries are asked without an account. For private images, Docker uses the login it already has, and Claude never sees that.
- Every start, stop, restart and update of containers needs your tap. Home Assistant can't be stopped. Your Linux user updates Compose projects, and only projects that Docker already knows. There are no free commands. Updates have no automatic way back, so pin the version of images that you don't want to change.
- In compose files, only the image version, restart policy, memory, CPU, time zone and healthcheck can be seen or changed. Your Linux user compares the file before and after, and refuses if anything else would differ. `.env` files are never opened by AI Mechanic (Docker itself does read them). The last 20 versions of changed files are in `~/ai-mechanic/compose-backups`.
- Protect your Telegram account with two-step verification: whoever can use it can also tap Allow.
- YAML edits keep your comments and folders. Home Assistant checks every change, and a file that causes a mistake is put back. Copies of the last 30 versions are in `ai_mechanic_backups`. Claude never sees `secrets.yaml`, and passwords written in other files are hidden. The sections `homeassistant`, `http`, `frontend`, `shell_command` and similar are off limits.
- Claude's note, its last changes and the last messages are kept in Home Assistant, so it knows what you were doing after a restart. Passwords it recognizes are left out.
- Custom integrations are made by others and get full access to Home Assistant. Those in the Marketplace's own list are installed after a backup and your tap. For any other on GitHub, Home Assistant downloads the code, refuses known signs of harm, and makes Claude read what stands out before you get to choose. The installed files must be exactly the ones that were checked, or they are removed again. This lowers the risk, but can't prove that code is safe. Extra Python packages and later updates aren't checked.
- Claude can only switch plugs, lights and helpers after your tap, for a test you asked for. Doors, gates, locks, alarms and sirens are refused, and so is switching off what looks like your router or server. That goes by name, so read what the request says. After an off-and-on test the device is switched on again, also if Home Assistant restarts in between.
- Sharing with Alexa or Google needs your tap, and can be undone. Locks, alarms, doors, gates, cameras and scripts can't be shared from here.
- Lifting a login ban is always one address at a time, after your tap. Claude can't add bans, change who may log in, or change the limit.
- An automation change is checked first, and the old version is kept for **undo**. Updates start after a backup, unless you ask for none. Waiting has limits: 45 minutes for a backup and 15 for each update. What takes longer isn't cut off, but no longer blocks the rest.
- Only allow yourself in Telegram: anyone on the allowlist can approve fixes.
- When you chat, the details Claude looks up, such as problems and the names and states of the entities for a card, are sent to Anthropic, like any other Claude conversation.

## Good to know
- Your own automations can message this chat too, with the action **AI Mechanic: Send message** (`ai_mechanic.send_message`). At most 20 per hour are sent, in case an automation runs wild.
- The Experiments dashboard only shows for administrators. You can edit the cards there yourself, and your version is the one that gets published.
- Cards can't include locks or alarms, or load anything from other websites. Dashboards that Home Assistant fills automatically, or that are written in YAML, can't be changed.
- If Claude stops, you get a message after about 30 minutes. This checks that Claude is running, not that it's still signed in.
- Claude Code's Telegram connection is a research preview and may change.
- Anthropic's Telegram plugin silently drops messages with text and pictures, lists or tables together ([known issue](https://github.com/anthropics/claude-plugins-official/issues/5724)). Before Claude starts, `fix-telegram.mjs` adds the missing piece to the plugin on your machine, and keeps the original next to it. It stops doing that once the plugin can do it itself. Turn it off with `AI_MECHANIC_FIX_TELEGRAM=no` in `~/.config/ai-mechanic/env`.
- Claude uses the Sonnet model to save usage. You can change it in `~/.config/ai-mechanic/env`.
- After a long chat and an hour without messages, Claude starts a fresh conversation with its notes. That uses less of your limit. An Allow button that is still open then stops working, so just ask again.
- To see Claude working: `tmux -L ai-mechanic attach`. Leave with Ctrl+B, then D.
