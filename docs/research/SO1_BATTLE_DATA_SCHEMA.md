# SO1 battle data and participant identity evidence

Research date 2026-12-07 (Asia/Shanghai). The owner supplied `so1-dump-64367.zip` from authorized SO1 research. ZIP CRC and all ten member entries in `SHA256SUMS.txt` passed. The ZIP SHA-256 is `244b72284839bf88b614d6b05dae46529c9e85a84d1d74744d24124bbfd29567`. Member hashes establish consistency with the supplied manifest. Endpoint identity is corroborated by the archive measurements and repository adapters. Keep the archive outside Git.

## Observed responses

The three calls use POST on `r1.lolso1.com`. The sampled success envelope contains string `errCode`, object `data`, and string `requestID`. The adapter also accepts the existing equivalent success codes.

| Endpoint | Inputs by field name | Response and purpose | Recorded wire / decoded bytes |
| --- | --- | --- | ---: |
| `/league/player/server_info` | `gameName`, `tagLine` | String `data.puuid` and `data.serverId` resolve the queried identity and server | 144 / 144 |
| `/league/player/overview` | `serverId`, `puuid` | `data.base` has string `gameName`, `tagLine`, `puuid`, and `privacy`, plus integer profile, progression, and activity values. `data.ranked.queues` is an object with six queue entries and per-queue rank, LP, win, and placement fields. The adapter also supports a list of queues | 464 / 1,344 |
| `/league/player/match_analysis` | `serverId`, `puuid`, `page`, `size`, `tag` | `data.matchHistory` is an array. `data.statistics` is an object with games, summary, champion, and position data. `data.relationship` has eight entries with player relationships and game counts | 45,204 / 373,290 |

Total recorded traffic was 45,812 compressed/on-wire response bytes and 374,778 decoded response bytes. The match section was 334,856 compact JSON bytes, including 319,732 participant bytes and 11,328 team bytes. Statistics and relationships were 27,700 and 10,610 bytes respectively. These are one captured query's measurements.

The sample contains 15 matches, 12 Hextech ARAM (queue 2400, `KIWI`) and three flex ranked (queue 440, `CLASSIC`). All 15 have two teams of five, with zero subteam IDs. Each match has integer `gameId`, `queueId` and timestamps, string `platformId`, `gameMode` and `endOfGameResult`, plus `participants` and `teams` arrays. Team rows have integer `teamId`, Boolean `win`, `bans` and `objectives`. A participant row has 82 fields in this sample. Champion, K/D/A, damage split and mitigation, gold, CS, items, spells, runes, position, outcome and subteam data provide the verified inputs used by the match model and legacy projection. Match-level bans and objective counts and target multikills are available separately. Pings, relationship totals and upstream aggregate denominators warrant separate semantic and data-use review before use. Arena, solo ranked, ordinary ARAM, errors, redaction and missing optional fields are covered by fictional cases only in this investigation.

| Archive layer | Size in bytes | Retained data |
| --- | ---: | --- |
| `04-legacy_mapped.json` | 336,395 | Basic profile, ranked queues, and all 15 match rows. All 150 participant objects match the original arrays exactly. `statistics` and `relationship` are dropped |
| `05-pretty.json` | 9,876 | Profile and rank summary and ten target-only recent match rows, 39 keys per row in the sample |
| `06-image_projection.json` | 4,322 | Existing overview image inputs and ten target rows, 21 keys per row |
| `08-image-response.json` and `battle-image.png` | 975 and 363,679 | Recorded HTTP 200, 506.3 ms, and a 980 × 1354 PNG from the older overview path |

The archived overview timing, projection size and PNG are historical observations. The BDU match benchmark uses the current renderer and fictional data.

## Field lineage and disclosure

| Field and verified source | Type and presence | Existing normalization and BDU-PI projection | Use, retention and disclosure |
| --- | --- | --- | --- |
| `match_analysis.data.matchHistory[].participants[].riotIdGameName` | Nonempty string, 150/150 raw and mapped | Display name component. The legacy adapter and parser preserve it. `_normalize_bdu_match` joins it with the validated tagline in a separate match-image projection | One bounded display string per eligible peer. The short-lived cache is the only retention beyond the current request |
| `match_analysis.data.matchHistory[].participants[].riotIdTagline` | Nonempty string, 150/150 raw and mapped | Tagline component. Same lineage as the name. Files 05 and 06 predate the live match-image projection | Same match-image scope. Missing, malformed or masked components leave the identity cell empty. Duplicate labels keep separate rows |
| `overview.data.base.gameName` and `tagLine` | Strings, both present in the sampled profile | Adapter composes the existing profile display name. `validate_battle_identity` compares both elements to the request and checks the independent server/PUUID binding. The match view prefers the mapped spelling only if both elements match the verified request under the existing trimming, NFC and casefold rules | Existing profile label may be used for the queried player on the already permitted match image. `view_match_player` is a view-local label. No new storage or API field |
| `server_info.data.puuid`, `overview.data.base.puuid`, `match_analysis…participants[].puuid` | Strings, 150/150 match participants | Used to bind the requested profile and require one matching participant per match. Normalized roster retains a Boolean `target` only | Required for internal validation. Excluded from BDU canonical and GroupGuard delivery |
| `match_analysis…gameId` and `platformId` | Integer and string in all 15 matches | Match identity is validated, deduplicated and used with the existing opaque context | Internal selection and snapshot matching. No new routing IDs in delivery |
| `match_analysis…participants[].teamId` and `playerSubteamId` | Integers, 150/150 each | Bounded normalized team ID, using subteam in Arena, with an unknown fallback | Existing roster and rendering only. Grouping is independent of display identity |
| `overview.data.base.privacy` | String in the sample | Existing snapshot admission/reuse checks only. Meanings beyond the documented local `PUBLIC` admission rule are unconfirmed | Does not establish peer disclosure, or an extra denial condition for a successful live query |

Both provider transports map into the legacy envelope before independent profile and match verification. Business normalization fills the legacy pretty and BDU v2 projections for the business cache and eligible pretty-only snapshots. View selection supplies the inputs for the PNG and delivery envelope. The shared business projection contains roster statistics. Normalization also builds display IDs from the authorized participant response, keyed by platform and match and aligned with the same bounded roster. Match selection uses the existing context and validated match key. The renderer sorts the display IDs together with their statistics and uses the verified profile label for the highlighted target.

The existing 60-second maximum business cache and per-name revocation cover the image projection together with the roster. Only image-enabled canonical and legacy match requests receive labels for the selected match. The labels stay out of the shared JSON model, text, forward, raw peer projection and snapshots. Snapshot reuse still requires the validated binding, successful admission, age within seven days, and the existing access path. Its roster can display the verified queried player. Long IDs use bounded text fitting in the existing column, with room reserved for ordinary taglines. The response envelopes and upstream request counts stay the same.

## Provider evidence and owner confirmation

| Question | Verified evidence and scope |
| --- | --- |
| Technical availability | The supplied archive establishes both components on the sampled SO1 participant records. The original match query already returns them. |
| Meaning of the fields | Riot defines the game name and tagline as the player-facing Riot ID. Its support FAQ describes where the full ID appears in Riot games and clients. The developer documentation uses PUUID separately for account lookup and API filtering. [Riot support FAQ](https://support.riotgames.com/en-us/riot/account/summoner-name-to-riot-id-transition-faq) · [League developer documentation](https://developer.riotgames.com/docs/lol#summoner-names-to-riot-ids) |
| Ordinary SO1 visibility | The public sign-in page offers account sign-in and WeChat QR login. SO1's in-game panel advertises live spectating, and LesoBot advertises its own chat match images. The owner confirmed that the normal signed-in completed-match roster displays peer Riot IDs. The archive's image is the local renderer's output. [SO1 sign-in](https://lolso1.com/login) · [SO1 in-game panel](https://lolso1.com/live-panel) · [LesoBot](https://lolso1.com/chat-bot) |
| SO1 downstream conditions | SO1's public agreement and disclaimer are dated 2026-01-01. The agreement prohibits infringing others' rights and bypassing access controls. The disclaimer describes the scope and term of SO1's own third-party data authorizations and its complaint and takedown process. The owner independently confirmed that GroupGuard QQ group delivery of these display IDs is permitted for this project. [SO1 service agreement](https://lolso1.com/docs/service-agreement) · [SO1 disclaimer](https://lolso1.com/docs/disclaimer) |
| Riot API policy scope | The League developer policy has a specific opt-in requirement for public display of custom-match history. The Riot API terms concern Riot API materials and require adherence to third-party rights. Applicability of those terms to the SO1-sourced data and the intended QQ audience has yet to be established. [League game policy](https://developer.riotgames.com/docs/lol#game-policy) · [Riot API terms](https://developer.riotgames.com/terms) |

The authorization and website-visibility findings are owner-provided confirmations dated 2026-12-07. The public documents are separate corroborating context. The approved projection is limited to valid display components from the authorized match response. Missing or masked fields stay unavailable. Refusals and snapshot admission use the existing controls.

## Reproduction and regression evidence

- Verify ZIP CRC and compare SHA-256 for each listed member against the manifest before inspection. Parse the JSON locally and count the direct participant keys and nonempty strings in both raw and mapped matches. Compare participant arrays exactly, then count field keys recursively in the normalized and image projections. Keep request bodies, identifier values and session material out of evidence logs and Git.
- `tests/test_bdu_model.py` generates a 15 × 10 fictional adapter fixture with complete, duplicate Unicode IDs, two teams per match, and stable internal keys. It verifies participant preservation through mapping and minimization at normalization. `tests/bdu_render_evidence.py` adds mixed and malformed optional identity values, standard and Arena rosters, and historical and long-name image cases.
- `tests/test_bdu_rendering.py` checks peer-to-row association, missing and masked labels, historical fallback, layout, transport and the legacy command path. The PR's Linux `bdu-render-evidence` artifact contains production-renderer, 30-iteration before and after comparisons using identical fictional inputs.
