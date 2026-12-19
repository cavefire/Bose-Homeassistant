# Privacy policy: usage statistics

This policy covers the optional usage statistics of the Bose integration for Home Assistant. Apart from these statistics, the integration only talks to your speakers and, if you sign in, to Bose; it sends nothing to the maintainer.

## Who is responsible

The maintainer of this integration. Name and contact details: [cavefire.net/imprint](https://cavefire.net/imprint).

## What is collected and why

When you add a speaker, the integration asks whether that speaker may send usage statistics. Only if you agree does it send one event per speaker when the speaker connects, at most once per start of Home Assistant.

An event contains:

- product name and product type of the speaker (for example `Bose Smart Ultra Soundbar`, `stevie`)
- region code (for example `GB`)
- software (firmware) version
- the list of API endpoints the speaker supports
- a one-way SHA-256 hash of the speaker ID, so that the same speaker is counted once
- the version of the integration

The event does not contain the speaker's name, serial number or ID, IP or MAC addresses, your Bose account, Home Assistant data or anything about what you play.

**Purpose:** to see which devices, firmware versions and features are in use, so that new devices can be supported, problems after firmware updates can be found and the next features can be chosen.

When the event is received, the server also sees the public IP address of your Home Assistant, as every server you connect to does. This data is only stored in the server logs for a short time and is not used for statistics.

## Legal basis

Your consent (Art. 6(1)(a) GDPR and § 25(1) TDDDG), given in the setup dialog or under **Configure** → **Analytics**. You can withdraw it there at any time for each speaker; this does not affect events sent before.

## Where the data is processed and for how long

The statistics are stored in a self-hosted instance of [OpenPanel](https://openpanel.dev) at `opapi.cavefire.net`, run by the maintainer. Its server is located in Germany at 1Blu.

The data is only stored for 12 month and is not sold or shared with third parties.

## Your rights

You have the right to access (Art. 15 GDPR), rectification (Art. 16), erasure (Art. 17), restriction of processing (Art. 18), data portability (Art. 20) and to object (Art. 21). To use them, contact the maintainer (see above). Because the events contain no name or contact details, please include the speaker ID hash if you want a request to cover specific data; it is logged by the integration at debug level.

You also have the right to lodge a complaint with a data protection supervisory authority (Art. 77 GDPR).

## Changes

Changes to this policy are made in this file; its history is visible in the repository.
