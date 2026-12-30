# Fetch Cards from the Internet

Orb can browse supported character-card repositories and open cards in the
character editor before you save them.

Open the character browser and select **Internet**.

## Supported sources

| Source | Format |
|---|---|
| **Chub** (`chub.ai`) | PNG cards |
| **Botbooru** (`botbooru.com`) | Tavern PNG cards |
| **Wyvern** (`wyvern.chat`) | JSON cards and merged embedded Worlds |
| **Cardex** (`cardex.zip`) | JSON cards with embedded Worlds and separate avatars |
| **Datacat** (`datacat.run`) | PNG cards built by the site's own pages |

## Browse

Enter a search term and press Enter. Results show the card name, avatar, and
creator, with the site's tallies underneath: rating, downloads, favorites, or
chats, whichever two the site reports first. A site that reports none shows when
the card was last updated. Hover the avatar for the tagline, every tally, the
token count, and tags. Use **Load More** for another page.

Select **🎲 Randomize** for a random batch. Botbooru uses its own random ordering,
and so does Cardex when the search box is empty; otherwise Orb selects a random page
from the available catalog. Random results
are one batch, so **Load More** is hidden for that view.

Chub refuses requests from servers, so your browser searches Chub directly. If
Chub blocks your connection (some regions and VPNs), the browser shows that instead
of results.

Cardex is an index of cards archived from many other sites, Chub, JanitorAI, and
RisuAI among them. It lists every rating without a sign-in, and leaves out cards that
are very short or have no image.

Datacat answers only its own pages and checks each card download with Cloudflare, so
Orb shows the site itself in place of the search row. Browse it as you would in a
tab, open a card, and select **Open in SillyTavern**: Datacat runs its check, builds
the card, and hands it to Orb's character editor. The button keeps that name because
Orb uses the import bridge Datacat built for SillyTavern. When you close the editor,
the library returns to the last Datacat list or search page you were on.

Cloudflare sometimes answers a Datacat page with its own check instead, and that
page cannot be shown inside another app. When the embedded site does not come up,
Orb says so above it: **Reload** starts again from Datacat's front page, and **Open
in a new tab** shows the page in a normal browser tab.

Orb reuses the card sites' HTTP connections. Chub, Wyvern, and
Cardex also remember the page counts of recent searches, separately for each query
and sign-in. The bounded count cache expires after five minutes; each Randomize
click still fetches fresh results from the site. If a catalog shrinks and the
chosen page is empty, Orb retries within the new bounds or on the first page.
Wyvern and Cardex need an extra lookup when they have no recent count.

## Site sign-in

Botbooru and Wyvern show guests only their SFW cards. When you select either one, a
sign-in row appears under the search bar. Sign in with an account on that site to
include exclusive cards in search and **🎲 Randomize** results. Botbooru asks for
the username, Wyvern for the account's email address. A Wyvern account made through
**Continue with Discord** or **Continue with Featherless** has no password, so it
cannot sign in from Orb.

Orb sends the password to the site once and stores only the session the site
returns. A Botbooru session lasts about 90 days. A Wyvern session lasts until the
password changes. When the site stops accepting the session, the row says the
sign-in has expired and results fall back to guest results until you sign in
again. **Sign out** forgets the session on this machine.

Preset exports leave out the session unless they include **Configs**, and
**Strip keys** removes it. Importing a preset never changes the sign-in on this
machine.

## Import

Select **Import** on a result. Orb downloads and parses the card, then opens the
character editor for preview. Nothing is added until you save it.

The card receives a stable ID. Importing the same card again updates the existing
character identity and keeps conversations linked to it instead of creating a
duplicate. For Datacat the ID comes from the site's character ID, because each
download builds a new PNG. For Cardex it comes from the card's permanent address,
because different cards there can share one image.
