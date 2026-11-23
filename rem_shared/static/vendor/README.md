# Vendored libraries

Downloaded once and committed; the apps never load assets from a CDN.

| Library | Version | License | File(s) |
|---|---|---|---|
| Leaflet | 1.9.4 | BSD-2-Clause | `leaflet-1.9.4.js`, `leaflet-1.9.4.css`, `images/` |
| SortableJS | 1.15.7 | MIT | `sortable-1.15.7.min.js` |
| Alpine.js | 3.14.9 | MIT | `alpine-3.14.9.min.js` |

Sources: unpkg.com/leaflet@1.9.4, unpkg.com/sortablejs@1.15.7, unpkg.com/alpinejs@3.14.9.
Leaflet's CSS references `images/` relative to itself, so keep that folder beside it.
