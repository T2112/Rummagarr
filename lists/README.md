# Lidarr genre starter lists

## Main custom list

https://raw.githubusercontent.com/T2112/lidarr-soulseek/main/lists/lidarr-custom-list.json

**Current status (2026-12-22 run):** **1058** unique MusicBrainz artist IDs. All names from artists.txt are covered via exact match, accent/variant, or known alias (e.g. Jackson 5 = The Jacksons, Debbie Harry = Deborah Harry, Mos Def = Yasiin Bey, Charlie Pride = Charley Pride, Damian Marley = Damian “Jr. Gong” Marley, Tchaikovsky = Пётр Ильич Чайковский, Go-Go's = The Go-Go’s / Go‐Go’s, Kitten & The Hip = Kitten and the Hip, D'Angelo = D’Angelo, Germs = The Germs (LA punk band 42c4b58d-2e28-41d4-bfe5-4edee68386cf), etc.). Queried 39 exact-name missing variants. MusicBrainz returned frequent 503 Service Temporarily Unavailable with backoff. All acceptable matches already present (e.g. Céline Dion, Stéphane Grappelli, Harry Connick, Jr., Howlin’ Wolf, T‐Bone Walker, Lightnin’ Hopkins, Toots & The Maytals, Ky‐Mani Marley, Lee “Scratch” Perry, Café Tacvba, Fito Páez, Los Auténticos Decadentes, Vicente Fernández, Alejandro Fernández, José José, Rocío Dúrcal, Willie Colón, Héctor Lavoe, Víctor Manuelle, Rubén Blades, Maria Bethânia, The O’Jays, Sinéad O’Connor, Go‐Go’s, Nick Cave & the Bad Seeds, The Crüxshadows, Kitten and the Hip). 1 candidate "The Germs" (Dutch group 8e19a0a0-e828-4816-bc82-43a2db7fff05) was incorrectly accepted by an initial resolver pass (exact name+score) and has been removed; intended LA punk band remains present as Germs (42c4b58d-2e28-41d4-bfe5-4edee68386cf). Remaining no-results/errors are known aliases already covered. 0 new IDs. 0 names from artists.txt pending by coverage.

(Full historical status notes retained locally; see previous commits for earlier run details.)
