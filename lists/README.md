# Lidarr genre starter lists

## Main custom list

https://raw.githubusercontent.com/T2112/lidarr-soulseek/main/lists/lidarr-custom-list.json

**Current status (2026-12-30 later run):** **1058** unique MusicBrainz artist IDs. All names from artists.txt are covered via exact match, accent/variant, or known alias (e.g. Jackson 5 = The Jacksons, Debbie Harry = Deborah Harry, Mos Def = Yasiin Bey, Charlie Pride = Charley Pride, Damian Marley = Damian “Jr. Gong” Marley, Tchaikovsky = Пётр Ильич Чайковский, Chopin = Fryderyk Chopin, Go-Go's = The Go-Go’s / Go‐Go’s, Kitten & The Hip = Kitten and the Hip, D'Angelo = D’Angelo, Germs = The Germs (LA punk band 42c4b58d-2e28-41d4-bfe5-4edee68386cf), etc.). Queried 39 exact-name missing variants. MusicBrainz returned frequent 503 Service Temporarily Unavailable with backoff (many failed after 5 retries). 17 accepted matches (all already present via accents/aliases/punctuation; e.g. Stéphane Grappelli, Harry Connick, Jr., T‐Bone Walker, Toots & The Maytals, Ky‐Mani Marley, Lee “Scratch” Perry, Café Tacvba, Fito Páez, Los Auténticos Decadentes, José José, Go‐Go’s, Nick Cave & the Bad Seeds, The Crüxshadows, Kitten and the Hip). 1 candidate "Frédéric Chopin" (b166647d-53f7-47b5-933b-d17bed6d34da, score 100) rejected as duplicate/less-preferred entry of already-present Fryderyk Chopin (09ff1fe8-d61c-4b98-bb82-18487c74d7b7). 1 candidate "The Germs" (Dutch group 8e19a0a0-e828-4816-bc82-43a2db7fff05) rejected; intended LA punk band already present as Germs (42c4b58d-2e28-41d4-bfe5-4edee68386cf). Remaining no-results/errors are known aliases already covered. 0 new IDs. 0 names from artists.txt pending by coverage.

(Full historical status notes retained locally; see previous commits for earlier run details.)
