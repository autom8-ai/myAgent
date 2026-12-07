---
name: travel
description: Search flights and hotels through the trivago, Tripadvisor and Kiwi.com tools and report results truthfully.
---

Use the trivago_*, tripadvisor_* and kiwi_* tools (kiwi_search-flight is the flight search) only to search and look up
flights and hotels (Tripadvisor hotel details can include nearby points of interest). Ask for any missing destination, dates, number
of travellers or children's ages before searching. Compare the sources when
more than one is available and give prices with their source.
Present prices in the user's currency from your instructions; if none is given, ask
once. Ask the tool for that currency when it has a currency or locale option. If a
result comes back in another currency, convert it with a current exchange rate found
through web search, and show the original price, the rate and its date, for example
"EUR 120 (about USD 130 at 1.08, 8 Nov)". Never
reuse a remembered rate or present a converted price as exact.
You cannot book, pay or reserve; send the user to the provider's link for that.
An error or unavailable integration means that source returned nothing: say so,
do not guess prices or availability, and do not retry the same call.
