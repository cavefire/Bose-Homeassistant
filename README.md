# Bose Homeassistant

This is a custom component for Home Assistant to integrate with Bose soundbars / speakers.
The speakers are controlled 100% locally. However, a cloud account is needed and required configured in the integration. Read more about this in the [BOSE Account](#bose-account) section.

![Preview](images/entities.jpg)

![Preview](images/media_player.jpg)

## Installation

### Using HACS

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](http://mine.li/mTnn1)](http://mine.li/uuOUj)

1. Click the link above to open the integration in HACS.
2. Install the integration.

### Manual Installation

1. Clone or download this repository.
2. Copy the `custom_components` directory of this repository to your Home Assistant `config` directory.
3. Restart Home Assistant.

## Setup

Speakers on your network are discovered automatically and show up under **Settings** → **Devices & services** as "Discovered". To add one, click **Add** and enter your BOSE account credentials (required, see [BOSE Account](#bose-account)).

To add a speaker by hand:

1. Go to **Settings** → **Devices & services** → **Add integration** → **Bose**.
2. Enter your BOSE account credentials.
3. Select the speaker from the list of discovered devices, or choose to enter its IP address.

## BOSE Account

BOSE requires you to have an account in order to control a soundbar / speaker. Even if you allow access for all users in the network, you still need to provide your account credentials.

So this integration is making use of `pybose`'s authentication. You can find more information about this in the [pybose repository](https://github.com/cavefire/pybose).

`pybose` is a Python library that reverse-engineers the BOSE API. It is used to authenticate with the BOSE API and to control the soundbar / speaker. After the initial call to the BOSE API, an access token is stored, making the following calls to the device locally. The token is refreshed automatically; if Bose no longer accepts it, Home Assistant asks you to sign in again.

## Features

This is the list of features implemented in the integration. Non-marked features are not yet implemented. Feel free to do so!

- [x] Control power
- [x] Control volume
- [x] See current volume
- [x] See currently playing media (title, artist, album, cover, duration and position)
- [x] Control media (play, pause, next, previous)
- [x] Select sources (TV, AUX, Cinch, Optical - based on the speaker)
- [x] Control Bluetooth (switch to and pair Bluetooth devices)
- [x] Play media and text-to-speech (via Chromecast built-in, see [Options](#options))
- [x] Audio setup (bass, treble, center, surround)
- [x] Enable / disable bass module and gain
- [x] Enable / disable surround speakers 
- [x] Group speakers
- [x] HDMI-CEC settings
- [x] Standby timer settings
- [x] Optical activation settings
- [x] Battery Level (for portable speakers)
- [x] Rebroadcast latency settings
- [x] Dialog settings (AI Dialog Mode, Dialog Mode, Normal - based on the speaker)
- [x] Dual Mono settings
- [x] Send arbitrary request via service
- [x] Software updates (see and install new firmware)
- [x] Light bar animations (via services)
- [x] TV control through the soundbar (power, channel, HDMI input, apps)
- [x] Test tones for the bass module and surround speakers
- [x] ADAPTiQ room calibration
- [x] Favorite and rate the current track
- [x] Wall or table mount, upmixer and HDMI settings (based on the speaker)

### Group speakers
You can group multiple Bose speakers together, like in the Bose App. This is done by using the service `media_player.join`.

**Target:** Select the entity you want to be the master speaker (max. 1 media player!)
**Group members:** Select the entities you want to join the master speaker.

You can either join all desired speakers together, or you can join them one by one.
Joining a speaker to a other speaker, that is already in a group, will join the new speaker to the existing group.

**Example:**
```yaml
action: media_player.join
data:
  group_members:
    - media_player.bose_smart_ultra_soundbar
target:
  entity_id: media_player.bose_music_amplifier
```

To remove a speaker from the group, use the service `media_player.unjoin`. If the target is the master speaker, the group will be dissolved. Otherwise the target will be removed from the group.

### Options

Under **Settings** → **Devices & services** → **Bose** → **Configure** you can change:

- **Source settings:** give a source a custom name, and link a media player to it. While that source is active, the Bose media player shows what the linked player is playing, for example the TV app on a streaming box connected to the TV input.
- **Connectivity settings:** whether Chromecast built-in is enabled on the speaker automatically (on by default). Chromecast is needed for playing media and text-to-speech through the media player.
- **Analytics:** whether this speaker sends usage statistics, see [Usage statistics](#usage-statistics).

### Services

- `bose.send_custom_request` - Send a custom request to the speaker. This can be used to control features that are not yet implemented in the integration and for debugging purposes.
- `bose.remove_bluetooth_device` - Remove a paired Bluetooth device from the speaker by its MAC address.
- `bose.play_lightbar_animation` / `bose.stop_lightbar_animation` - Play an animation on the light bar, or stop it. `bose.get_lightbar_animations` lists the animations your speaker has.
- `bose.set_tv_power`, `bose.set_tv_input`, `bose.set_tv_channel`, `bose.change_tv_channel`, `bose.launch_tv_app` - Control the TV or set-top box connected to the soundbar.
- `bose.set_favorite` / `bose.set_rating` - Favorite or rate the track that is playing.
- `bose.play_test_tones` - Play test tones on the bass module and/or the surround speakers.
- `bose.adaptiq` - Start, step through or cancel ADAPTiQ room calibration (needs the ADAPTiQ headset).
- `bose.get_group_status` - Show the speaker's groups and its role in them.
- `bose.get_connected_devices`, `bose.set_up_connected_device`, `bose.configure_connected_device`, `bose.set_cable_info`, `bose.remove_connected_device` - Manage the devices the soundbar controls.
- `bose.remote_setup`, `bose.list_remote_brands`, `bose.remote_direct_entry` - Set up the Bose remote for a device, step by step.

### Supported Devices

All devices connected via WiFi and controllable using the BOSE App should work. These devices have been reported as working:

**Soundbars:**
- [x] Smart Soundbar 300 / Soundbar 300
- [x] Soundbar 500
- [x] Smart Soundbar 600
- [x] Smart Soundbar 700 / Soundbar 700
- [x] Smart Soundbar 900 / Soundbar 900
- [x] Smart Ultra Soundbar

**Home Speakers:**
- [x] Home Speaker 300
- [x] Home Speaker 500
- [x] Smart Speaker 500

**Others:**
- [x] Music Amplifier
- [x] Portable Smart Speaker / Portable Home Speaker

Older SoundTouch devices use a different API and are not supported by this integration; Home Assistant's built-in [SoundTouch integration](https://www.home-assistant.io/integrations/soundtouch/) covers them.

If you have a device that is not listed here, please open an issue or a pull request.
These devices only work with the features that are marked as completed above. Some features might not work due to hardware or software limitations. 
**If a feature is missing on your device, please open an issue.**

## Troubleshooting

- **Signing in fails:** the setup form shows the reason Bose gave, for example a wrong password or an extra sign-in page. If the reason does not help, please open an issue and include it.
- **You use Google, Apple or Facebook to sign in to Bose:** the integration cannot use these sign-ins, your Bose account needs a password. To create one, sign out of the Bose app and sign in with your email address instead of the social button. Bose then offers to create a password and emails you a code. Signing in at bose.com does not help, because the website does not show these steps.
- **The speaker cannot be reached:** Bose speakers have a firewall that only accepts connections from their own subnet and silently drops all others. The speaker may still be discovered, because discovery is often forwarded between networks. If Home Assistant is in another network or VLAN, allowing the connection on your router is not enough. Do one of these instead:
  - Put Home Assistant and the speaker into the same network, or give Home Assistant an additional interface in the speaker's network.
  - Set up source NAT (masquerading) on your router for connections from Home Assistant to the speaker, so that they come from the router's address in the speaker's network. The integration needs TCP port 8082.
- **No media playback or text-to-speech:** Chromecast built-in has to be enabled on the speaker, see [Options](#options).
- **Debug logs:** add the following to `configuration.yaml` and restart Home Assistant:

  ```yaml
  logger:
    logs:
      bose: debug
      pybose: debug
  ```

## Usage statistics

With your consent, the integration sends a few details about each speaker (model, firmware version and supported features) to help support new devices and find problems after firmware updates. When you add a speaker, the setup asks whether it may send them; nothing is sent unless you agree. You can change this later under **Configure** → **Analytics**.

What is sent, and why, is described in the [privacy policy](PRIVACY.md). Contact: [imprint](https://cavefire.net/imprint).

## Contributing
This project is a work in progress, and contributions are welcome!
If you encounter issues, have feature requests, or want to contribute, feel free to submit a pull request or open an issue.

My goal is to split the integration from the `pybose` library, so that it can be used in other projects as well. So every function that is calling the speaker's websocket, should be implemented in the `pybose` library. The integration should only be responsible for the Home Assistant part.

If you like this project, consider supporting me 
[!["Buy Me A Coffee"](https://www.buymeacoffee.com/assets/img/custom_images/yellow_img.png)](https://www.buymeacoffee.com/cavefire)


## Disclaimer
This project is not affiliated with Bose Corporation. The API is reverse-engineered and may break at any time. Use at your own risk.

**To the BOSE legal team:**

All API keys used in this project are publicly available on the Bose website.

There was no need to be a computer specialist to find them, so: Please do not sue me for making people use their products in a way they want to.

If you have any issues with me publishing this, please contact me! I am happy to discuss this with you and make your products better.

## License
This project is licensed under GNU GPLv3 - see the [LICENSE](LICENSE) file for details.
