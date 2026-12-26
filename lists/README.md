# Lidarr genre starter lists

## Main custom list

https://raw.githubusercontent.com/T2112/lidarr-soulseek/main/lists/lidarr-custom-list.json

**Current status (2026-12-26 run):** **1058** unique MusicBrainz artist IDs. All names from artists.txt are covered via exact match, accent/variant, or known alias (e.g. Jackson 5 = The Jacksons, Debbie Harry = Deborah Harry, Mos Def = Yasiin Bey, Charlie Pride = Charley Pride, Damian Marley = Damian “Jr. Gong” Marley, Tchaikovsky = Пётр Ильич Чайковский, Go-Go's = The Go-Go’s / Go‐Go’s, Kitten & The Hip = Kitten and the Hip, D'Angelo = D’Angelo, Germs = The Germs (LA punk band 42c4b58d-2e28-41d4-bfe5-4edee68386cf), etc.). Queried 11 exact-name missing variants. MusicBrainz returned frequent 503 Service Temporarily Unavailable with backoff (several failed after retries). Successful accepts (all already present): Toots & The Maytals (29730ee3-e1c7-4e28-9ccd-3a0e6b0e8103), Nick Cave & the Bad Seeds (172e1f1a-504d-4488-b053-6344ba63e6d0), Kitten and the Hip (4f3d36be-5fb5-44ba-943a-de4c54204630). Remaining no-results/errors are known aliases already covered. 0 new IDs. 0 names from artists.txt pending by coverage.

(Full historical status notes retained locally; see previous commits for earlier run details.)
