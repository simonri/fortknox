"""Counterpart resolver: the seed of the shared brand directory (port of src/lib/parties/resolver/directory-seed.ts,
ported early by parties.api.01 for the pre-classifier; generated from the TS array by value).

Half of all outgoing bank rows across the fleet carry a key seen in three or more companies (read-only count,
2026-09-08). These are the names behind those keys, written once so no company and no model call has to work them out
again. Matching is on whole tokens of the pre-cleaned string, longest pattern first, so "apple.com/bill" wins over
"apple" and "sl" never fires inside "slack".

Brand level only: a merchant, an authority, a bank or a payment rail. Persons never belong here. The table
counterparty_directory extends this list with readings promoted from two or more companies.
"""

from dataclasses import dataclass
from typing import Literal

type DirectoryKind = Literal["merchant", "authority", "bank", "rail"]


@dataclass(frozen=True, slots=True)
class DirectoryEntry:
  # Whole-token patterns against the pre-cleaned lowercase string.
  patterns: tuple[str, ...]
  name: str
  kind: DirectoryKind
  # Bankgiro or plusgiro numbers that identify the payee outright.
  giro: tuple[str, ...] = ()
  country: str | None = None
  # Swedish, 2 to 6 words: what the counterpart sells.
  what: str | None = None
  logo_domain: str | None = None


DIRECTORY_SEED: tuple[DirectoryEntry, ...] = (
  DirectoryEntry(
    patterns=('skatteverket', 'skatteverk', 'skatteverket skatt', 'skatteverket moms', 'skv'),
    giro=('5050-1055',),
    name='Skatteverket',
    kind='authority',
    country='SE',
    what='Skatter och avgifter',
    logo_domain='skatteverket.se',
  ),
  DirectoryEntry(patterns=('bolagsverket',), name='Bolagsverket', kind='authority', country='SE', what='Registreringsavgifter', logo_domain='bolagsverket.se'),
  DirectoryEntry(
    patterns=('transportstyrelsen', 'transportstyrels', 'transportstyrelsen fordon'),
    name='Transportstyrelsen',
    kind='authority',
    country='SE',
    what='Fordonsskatt och avgifter',
    logo_domain='transportstyrelsen.se',
  ),
  DirectoryEntry(
    patterns=('forsakringskassan', 'försäkringskassan'), name='Försäkringskassan', kind='authority', country='SE', logo_domain='forsakringskassan.se'
  ),
  DirectoryEntry(patterns=('kronofogden',), name='Kronofogden', kind='authority', country='SE', logo_domain='kronofogden.se'),
  DirectoryEntry(patterns=('tullverket',), name='Tullverket', kind='authority', country='SE', what='Tull och importmoms', logo_domain='tullverket.se'),
  DirectoryEntry(patterns=('prv',), name='Patent- och registreringsverket', kind='authority', country='SE', logo_domain='prv.se'),
  DirectoryEntry(
    patterns=('klarna', 'klarna ab', 'klarna bank'), name='Klarna', kind='rail', country='SE', what='Betalningar och fakturaköp', logo_domain='klarna.com'
  ),
  DirectoryEntry(patterns=('paypal', 'paypal europe'), name='PayPal', kind='rail', what='Betalningar', logo_domain='paypal.com'),
  DirectoryEntry(patterns=('stripe', 'stripe payments'), name='Stripe', kind='rail', what='Kortinlösen och avgifter', logo_domain='stripe.com'),
  DirectoryEntry(
    patterns=('zettle', 'izettle', 'zettle by paypal'), name='Zettle', kind='rail', country='SE', what='Kortterminal och avgifter', logo_domain='zettle.com'
  ),
  DirectoryEntry(patterns=('swish',), name='Swish', kind='rail', country='SE', what='Betalningar', logo_domain='swish.nu'),
  DirectoryEntry(patterns=('bankgirot', 'bankgiro'), name='Bankgirot', kind='rail', country='SE', logo_domain='bankgirot.se'),
  DirectoryEntry(
    patterns=('paddle', 'paddle.net', 'paddle.com'), name='Paddle', kind='rail', country='GB', what='Betalningar för mjukvara', logo_domain='paddle.com'
  ),
  DirectoryEntry(patterns=('shopify', 'shopify payments'), name='Shopify', kind='rail', what='E-handelsplattform', logo_domain='shopify.com'),
  DirectoryEntry(patterns=('qliro', 'qliro ab'), name='Qliro', kind='rail', country='SE', what='Betalningar och fakturaköp', logo_domain='qliro.com'),
  DirectoryEntry(
    patterns=('svea', 'svea bank', 'svea ekonomi', 'svea inkasso'),
    name='Svea',
    kind='rail',
    country='SE',
    what='Fakturaköp och inkasso',
    logo_domain='svea.com',
  ),
  DirectoryEntry(patterns=('trustly',), name='Trustly', kind='rail', country='SE', logo_domain='trustly.com'),
  DirectoryEntry(
    patterns=('wise', 'wise charges', 'transferwise'), name='Wise', kind='bank', country='GB', what='Valutaväxling och avgifter', logo_domain='wise.com'
  ),
  DirectoryEntry(patterns=('revolut',), name='Revolut', kind='bank', country='GB', logo_domain='revolut.com'),
  DirectoryEntry(patterns=('lunar', 'lunar plan', 'lunar bank'), name='Lunar', kind='bank', country='DK', what='Bankavgifter', logo_domain='lunar.app'),
  DirectoryEntry(patterns=('mynt', 'mynt ab'), name='Mynt', kind='bank', country='SE', what='Företagskort', logo_domain='mynt.com'),
  DirectoryEntry(patterns=('pleo',), name='Pleo', kind='bank', country='DK', what='Företagskort', logo_domain='pleo.io'),
  DirectoryEntry(
    patterns=('fortnox finans', 'fortnox finans ab'),
    name='Fortnox Finans',
    kind='bank',
    country='SE',
    what='Fakturaköp och finansiering',
    logo_domain='fortnox.se',
  ),
  DirectoryEntry(
    patterns=('anthropic', 'anthropic claude', 'claude', 'claude sub', 'claude.ai'),
    name='Anthropic',
    kind='merchant',
    country='US',
    what='AI-assistent (Claude), SaaS',
    logo_domain='anthropic.com',
  ),
  DirectoryEntry(
    patterns=('openai', 'openai chatgpt', 'chatgpt', 'chatgpt subscr'),
    name='OpenAI',
    kind='merchant',
    country='US',
    what='AI-assistent (ChatGPT), SaaS',
    logo_domain='openai.com',
  ),
  DirectoryEntry(patterns=('lovable',), name='Lovable', kind='merchant', country='SE', what='AI-utvecklingsverktyg, SaaS', logo_domain='lovable.dev'),
  DirectoryEntry(
    patterns=('cursor', 'cursor ai', 'anysphere'), name='Cursor', kind='merchant', country='US', what='AI-kodredigerare, SaaS', logo_domain='cursor.com'
  ),
  DirectoryEntry(patterns=('github', 'github inc'), name='GitHub', kind='merchant', country='US', what='Kodhosting, SaaS', logo_domain='github.com'),
  DirectoryEntry(
    patterns=('google workspace', 'google gsuite', 'gsuite'),
    name='Google Workspace',
    kind='merchant',
    country='IE',
    what='E-post och kontorsprogram, SaaS',
    logo_domain='google.com',
  ),
  DirectoryEntry(
    patterns=('google cloud', 'google cloud emea'), name='Google Cloud', kind='merchant', country='IE', what='Molntjänster', logo_domain='cloud.google.com'
  ),
  DirectoryEntry(
    patterns=('google ads', 'google adwords', 'googleads'), name='Google Ads', kind='merchant', country='IE', what='Annonsering', logo_domain='ads.google.com'
  ),
  DirectoryEntry(
    patterns=('google one', 'google play', 'google youtube', 'youtube premium', 'youtubepremium', 'google'),
    name='Google',
    kind='merchant',
    country='IE',
    what='Molntjänster och annonser',
    logo_domain='google.com',
  ),
  DirectoryEntry(
    patterns=('microsoft', 'msbill.info', 'microsoft azure', 'azure'),
    name='Microsoft',
    kind='merchant',
    country='IE',
    what='Programvara och molntjänster',
    logo_domain='microsoft.com',
  ),
  DirectoryEntry(
    patterns=('apple.com/bill', 'apple.combill', 'applecombill', 'apple com bill', 'apple'),
    name='Apple',
    kind='merchant',
    country='IE',
    what='Appar, prenumerationer och hårdvara',
    logo_domain='apple.com',
  ),
  DirectoryEntry(
    patterns=('amazon web services', 'aws emea', 'aws', 'amazon aws'),
    name='Amazon Web Services',
    kind='merchant',
    country='LU',
    what='Molntjänster',
    logo_domain='aws.amazon.com',
  ),
  DirectoryEntry(
    patterns=('amazon', 'amazon se', 'amazon.se', 'amzn mktp', 'amznmktplc', 'amazonmktplc', 'amazon eu', 'amazon prime'),
    name='Amazon',
    kind='merchant',
    country='LU',
    what='Näthandel',
    logo_domain='amazon.se',
  ),
  DirectoryEntry(
    patterns=('adobe', 'adobe systems', 'adobe inc'), name='Adobe', kind='merchant', country='IE', what='Kreativ programvara, SaaS', logo_domain='adobe.com'
  ),
  DirectoryEntry(patterns=('figma',), name='Figma', kind='merchant', country='US', what='Designverktyg, SaaS', logo_domain='figma.com'),
  DirectoryEntry(patterns=('canva',), name='Canva', kind='merchant', country='AU', what='Designverktyg, SaaS', logo_domain='canva.com'),
  DirectoryEntry(
    patterns=('notion', 'notion labs'), name='Notion', kind='merchant', country='US', what='Dokument och planering, SaaS', logo_domain='notion.so'
  ),
  DirectoryEntry(patterns=('slack', 'slack technologies'), name='Slack', kind='merchant', country='IE', what='Teamchatt, SaaS', logo_domain='slack.com'),
  DirectoryEntry(patterns=('zoom', 'zoom.us', 'zoom video'), name='Zoom', kind='merchant', country='US', what='Videomöten, SaaS', logo_domain='zoom.us'),
  DirectoryEntry(
    patterns=('linkedin', 'linkedin pre', 'linkedin premium'),
    name='LinkedIn',
    kind='merchant',
    country='IE',
    what='Rekrytering och annonsering',
    logo_domain='linkedin.com',
  ),
  DirectoryEntry(
    patterns=('facebk', 'facebook', 'meta platforms', 'meta ads', 'fb ads', 'meta'),
    name='Meta',
    kind='merchant',
    country='IE',
    what='Annonsering (Facebook, Instagram)',
    logo_domain='meta.com',
  ),
  DirectoryEntry(patterns=('reddit', 'reddit nl ads'), name='Reddit', kind='merchant', country='NL', what='Annonsering', logo_domain='reddit.com'),
  DirectoryEntry(patterns=('x corp', 'twitter'), name='X', kind='merchant', country='IE', what='Annonsering och prenumeration', logo_domain='x.com'),
  DirectoryEntry(patterns=('dropbox',), name='Dropbox', kind='merchant', country='IE', what='Fillagring, SaaS', logo_domain='dropbox.com'),
  DirectoryEntry(patterns=('atlassian',), name='Atlassian', kind='merchant', country='AU', what='Utvecklarverktyg (Jira), SaaS', logo_domain='atlassian.com'),
  DirectoryEntry(patterns=('jetbrains',), name='JetBrains', kind='merchant', country='CZ', what='Utvecklarverktyg, SaaS', logo_domain='jetbrains.com'),
  DirectoryEntry(patterns=('digitalocean',), name='DigitalOcean', kind='merchant', country='US', what='Molnservrar', logo_domain='digitalocean.com'),
  DirectoryEntry(patterns=('hetzner', 'hetzner online'), name='Hetzner', kind='merchant', country='DE', what='Servrar och hosting', logo_domain='hetzner.com'),
  DirectoryEntry(patterns=('vercel', 'vercel inc'), name='Vercel', kind='merchant', country='US', what='Webbhosting, SaaS', logo_domain='vercel.com'),
  DirectoryEntry(patterns=('netlify',), name='Netlify', kind='merchant', country='US', what='Webbhosting, SaaS', logo_domain='netlify.com'),
  DirectoryEntry(patterns=('railway', 'railway corp'), name='Railway', kind='merchant', country='US', what='Apphosting, SaaS', logo_domain='railway.app'),
  DirectoryEntry(patterns=('supabase',), name='Supabase', kind='merchant', country='US', what='Databas och backend, SaaS', logo_domain='supabase.com'),
  DirectoryEntry(patterns=('cloudflare',), name='Cloudflare', kind='merchant', country='US', what='DNS, CDN och säkerhet', logo_domain='cloudflare.com'),
  DirectoryEntry(
    patterns=('namecheap', 'name-cheap.com', 'name cheap'), name='Namecheap', kind='merchant', country='US', what='Domäner', logo_domain='namecheap.com'
  ),
  DirectoryEntry(patterns=('godaddy',), name='GoDaddy', kind='merchant', country='US', what='Domäner och hosting', logo_domain='godaddy.com'),
  DirectoryEntry(patterns=('loopia',), name='Loopia', kind='merchant', country='SE', what='Domäner och hosting', logo_domain='loopia.se'),
  DirectoryEntry(patterns=('one.com', 'one com'), name='one.com', kind='merchant', country='DK', what='Domäner och hosting', logo_domain='one.com'),
  DirectoryEntry(
    patterns=('squarespace', 'sqsp'), name='Squarespace', kind='merchant', country='IE', what='Webbplatsbyggare, SaaS', logo_domain='squarespace.com'
  ),
  DirectoryEntry(patterns=('wix', 'wix.com'), name='Wix', kind='merchant', country='IL', what='Webbplatsbyggare, SaaS', logo_domain='wix.com'),
  DirectoryEntry(patterns=('webflow',), name='Webflow', kind='merchant', country='US', what='Webbplatsbyggare, SaaS', logo_domain='webflow.com'),
  DirectoryEntry(patterns=('framer', 'framer b.v.'), name='Framer', kind='merchant', country='NL', what='Webbdesignverktyg, SaaS', logo_domain='framer.com'),
  DirectoryEntry(
    patterns=('1password', 'agilebits'), name='1Password', kind='merchant', country='CA', what='Lösenordshanterare, SaaS', logo_domain='1password.com'
  ),
  DirectoryEntry(patterns=('resend',), name='Resend', kind='merchant', country='US', what='E-postutskick via API', logo_domain='resend.com'),
  DirectoryEntry(patterns=('twilio',), name='Twilio', kind='merchant', country='US', what='SMS och telefoni via API', logo_domain='twilio.com'),
  DirectoryEntry(patterns=('sendgrid',), name='SendGrid', kind='merchant', country='US', what='E-postutskick via API', logo_domain='sendgrid.com'),
  DirectoryEntry(
    patterns=('mailchimp', 'intuit mailchimp'), name='Mailchimp', kind='merchant', country='US', what='Nyhetsbrev, SaaS', logo_domain='mailchimp.com'
  ),
  DirectoryEntry(patterns=('hubspot',), name='HubSpot', kind='merchant', country='IE', what='CRM, SaaS', logo_domain='hubspot.com'),
  DirectoryEntry(patterns=('pipedrive',), name='Pipedrive', kind='merchant', country='EE', what='CRM, SaaS', logo_domain='pipedrive.com'),
  DirectoryEntry(patterns=('zapier',), name='Zapier', kind='merchant', country='US', what='Automatisering, SaaS', logo_domain='zapier.com'),
  DirectoryEntry(patterns=('elevenlabs',), name='ElevenLabs', kind='merchant', country='US', what='AI-röst, SaaS', logo_domain='elevenlabs.io'),
  DirectoryEntry(patterns=('midjourney',), name='Midjourney', kind='merchant', country='US', what='AI-bildgenerering, SaaS', logo_domain='midjourney.com'),
  DirectoryEntry(patterns=('higgsfield',), name='Higgsfield', kind='merchant', country='US', what='AI-videogenerering, SaaS', logo_domain='higgsfield.ai'),
  DirectoryEntry(patterns=('replit',), name='Replit', kind='merchant', country='US', what='Utvecklingsmiljö, SaaS', logo_domain='replit.com'),
  DirectoryEntry(patterns=('fortnox', 'fortnox ab'), name='Fortnox', kind='merchant', country='SE', what='Ekonomiprogram, SaaS', logo_domain='fortnox.se'),
  DirectoryEntry(patterns=('bokio',), name='Bokio', kind='merchant', country='SE', what='Ekonomiprogram, SaaS', logo_domain='bokio.se'),
  DirectoryEntry(patterns=('visma', 'visma spcs'), name='Visma', kind='merchant', country='SE', what='Ekonomiprogram, SaaS', logo_domain='visma.se'),
  DirectoryEntry(
    patterns=('bjorn lunden', 'björn lundén', 'bl administration'),
    name='Björn Lundén',
    kind='merchant',
    country='SE',
    what='Ekonomiprogram, SaaS',
    logo_domain='bjornlunden.se',
  ),
  DirectoryEntry(patterns=('spotify',), name='Spotify', kind='merchant', country='SE', what='Musikströmning', logo_domain='spotify.com'),
  DirectoryEntry(patterns=('netflix', 'netflix.com'), name='Netflix', kind='merchant', country='NL', what='Videoströmning', logo_domain='netflix.com'),
  DirectoryEntry(
    patterns=('disney plus', 'disney+', 'disneyplus'), name='Disney+', kind='merchant', country='NL', what='Videoströmning', logo_domain='disneyplus.com'
  ),
  DirectoryEntry(
    patterns=('telia', 'telia sverige', 'telia company'), name='Telia', kind='merchant', country='SE', what='Telefoni och bredband', logo_domain='telia.se'
  ),
  DirectoryEntry(
    patterns=('telenor', 'telenor sverige'), name='Telenor', kind='merchant', country='SE', what='Telefoni och bredband', logo_domain='telenor.se'
  ),
  DirectoryEntry(patterns=('tre', 'tre sverige', 'hi3g'), name='Tre', kind='merchant', country='SE', what='Mobiltelefoni', logo_domain='tre.se'),
  DirectoryEntry(patterns=('comviq',), name='Comviq', kind='merchant', country='SE', what='Mobiltelefoni', logo_domain='comviq.se'),
  DirectoryEntry(patterns=('tele2',), name='Tele2', kind='merchant', country='SE', what='Telefoni och bredband', logo_domain='tele2.se'),
  DirectoryEntry(patterns=('bahnhof',), name='Bahnhof', kind='merchant', country='SE', what='Bredband', logo_domain='bahnhof.se'),
  DirectoryEntry(patterns=('vattenfall',), name='Vattenfall', kind='merchant', country='SE', what='El', logo_domain='vattenfall.se'),
  DirectoryEntry(patterns=('fortum',), name='Fortum', kind='merchant', country='SE', what='El', logo_domain='fortum.se'),
  DirectoryEntry(patterns=('eon', 'e.on'), name='E.ON', kind='merchant', country='SE', what='El', logo_domain='eon.se'),
  DirectoryEntry(patterns=('ellevio',), name='Ellevio', kind='merchant', country='SE', what='Elnät', logo_domain='ellevio.se'),
  DirectoryEntry(
    patterns=('lansforsakringar', 'länsförsäkringar', 'lansforsakri', 'länsförsäkri'),
    name='Länsförsäkringar',
    kind='merchant',
    country='SE',
    what='Försäkring och bank',
    logo_domain='lansforsakringar.se',
  ),
  DirectoryEntry(
    patterns=('trygg-hansa', 'trygg hansa', 'trygghansa'), name='Trygg-Hansa', kind='merchant', country='SE', what='Försäkring', logo_domain='trygghansa.se'
  ),
  DirectoryEntry(patterns=('folksam',), name='Folksam', kind='merchant', country='SE', what='Försäkring', logo_domain='folksam.se'),
  DirectoryEntry(
    patterns=('if skadeforsakring', 'if skadeförsäkring', 'if forsakring', 'if försäkring'),
    name='If',
    kind='merchant',
    country='SE',
    what='Försäkring',
    logo_domain='if.se',
  ),
  DirectoryEntry(patterns=('hedvig',), name='Hedvig', kind='merchant', country='SE', what='Försäkring', logo_domain='hedvig.com'),
  DirectoryEntry(patterns=('unionen',), name='Unionen', kind='merchant', country='SE', what='Fackavgift', logo_domain='unionen.se'),
  DirectoryEntry(patterns=('clas ohlson',), name='Clas Ohlson', kind='merchant', country='SE', what='Hemelektronik och verktyg', logo_domain='clasohlson.com'),
  DirectoryEntry(
    patterns=('kjell', 'kjell & company', 'kjell company', 'kjell och company'),
    name='Kjell & Company',
    kind='merchant',
    country='SE',
    what='Elektronik och kablar',
    logo_domain='kjell.com',
  ),
  DirectoryEntry(patterns=('elgiganten', 'elgiganten.se'), name='Elgiganten', kind='merchant', country='SE', what='Hemelektronik', logo_domain='elgiganten.se'),
  DirectoryEntry(patterns=('netonnet',), name='NetOnNet', kind='merchant', country='SE', what='Hemelektronik', logo_domain='netonnet.se'),
  DirectoryEntry(
    patterns=('dustin', 'dustin sverige', 'dustin sverige ab'), name='Dustin', kind='merchant', country='SE', what='IT-utrustning', logo_domain='dustin.se'
  ),
  DirectoryEntry(patterns=('webhallen',), name='Webhallen', kind='merchant', country='SE', what='IT och hemelektronik', logo_domain='webhallen.com'),
  DirectoryEntry(patterns=('inet',), name='Inet', kind='merchant', country='SE', what='Datorer och komponenter', logo_domain='inet.se'),
  DirectoryEntry(patterns=('komplett',), name='Komplett', kind='merchant', country='NO', what='IT och hemelektronik', logo_domain='komplett.se'),
  DirectoryEntry(
    patterns=('jula', 'jula sverige', 'jula sverige ab'), name='Jula', kind='merchant', country='SE', what='Verktyg och förbrukning', logo_domain='jula.se'
  ),
  DirectoryEntry(patterns=('byggmax',), name='Byggmax', kind='merchant', country='SE', what='Byggvaror', logo_domain='byggmax.se'),
  DirectoryEntry(patterns=('bauhaus',), name='Bauhaus', kind='merchant', country='SE', what='Byggvaror', logo_domain='bauhaus.se'),
  DirectoryEntry(patterns=('hornbach',), name='Hornbach', kind='merchant', country='SE', what='Byggvaror', logo_domain='hornbach.se'),
  DirectoryEntry(patterns=('ikea',), name='IKEA', kind='merchant', country='SE', what='Möbler och inredning', logo_domain='ikea.com'),
  DirectoryEntry(patterns=('jysk',), name='JYSK', kind='merchant', country='DK', what='Möbler och inredning', logo_domain='jysk.se'),
  DirectoryEntry(
    patterns=('ica', 'ica supermarket', 'ica maxi', 'maxi ica', 'ica kvantum', 'ica nara', 'ica nära'),
    name='ICA',
    kind='merchant',
    country='SE',
    what='Livsmedel',
    logo_domain='ica.se',
  ),
  DirectoryEntry(patterns=('coop',), name='Coop', kind='merchant', country='SE', what='Livsmedel', logo_domain='coop.se'),
  DirectoryEntry(patterns=('willys',), name='Willys', kind='merchant', country='SE', what='Livsmedel', logo_domain='willys.se'),
  DirectoryEntry(patterns=('hemkop', 'hemköp'), name='Hemköp', kind='merchant', country='SE', what='Livsmedel', logo_domain='hemkop.se'),
  DirectoryEntry(patterns=('lidl',), name='Lidl', kind='merchant', country='SE', what='Livsmedel', logo_domain='lidl.se'),
  DirectoryEntry(patterns=('systembolaget',), name='Systembolaget', kind='merchant', country='SE', what='Alkohol', logo_domain='systembolaget.se'),
  DirectoryEntry(patterns=('apoteket', 'apoteket ab'), name='Apoteket', kind='merchant', country='SE', what='Apotek', logo_domain='apoteket.se'),
  DirectoryEntry(
    patterns=('kronans apotek', 'kronans apotek ab'), name='Kronans Apotek', kind='merchant', country='SE', what='Apotek', logo_domain='kronansapotek.se'
  ),
  DirectoryEntry(
    patterns=('apotek hjartat', 'apotek hjärtat'), name='Apotek Hjärtat', kind='merchant', country='SE', what='Apotek', logo_domain='apotekhjartat.se'
  ),
  DirectoryEntry(patterns=('pressbyran', 'pressbyrån'), name='Pressbyrån', kind='merchant', country='SE', what='Kiosk', logo_domain='pressbyran.se'),
  DirectoryEntry(patterns=('7-eleven', '7 eleven', 'seven eleven'), name='7-Eleven', kind='merchant', country='SE', what='Kiosk', logo_domain='7-eleven.se'),
  DirectoryEntry(patterns=('espresso house',), name='Espresso House', kind='merchant', country='SE', what='Kafé', logo_domain='espressohouse.com'),
  DirectoryEntry(patterns=('max burgers', 'max burger', 'max hamburgare'), name='MAX', kind='merchant', country='SE', what='Restaurang', logo_domain='max.se'),
  DirectoryEntry(patterns=('mcdonalds', "mcdonald's", 'mcd'), name="McDonald's", kind='merchant', country='SE', what='Restaurang', logo_domain='mcdonalds.com'),
  DirectoryEntry(patterns=('foodora', 'foodora ab'), name='Foodora', kind='merchant', country='SE', what='Matleverans', logo_domain='foodora.se'),
  DirectoryEntry(patterns=('wolt',), name='Wolt', kind='merchant', country='FI', what='Matleverans', logo_domain='wolt.com'),
  DirectoryEntry(patterns=('uber eats', 'ubereats'), name='Uber Eats', kind='merchant', country='NL', what='Matleverans', logo_domain='ubereats.com'),
  DirectoryEntry(
    patterns=('h&m', 'h & m', 'hennes mauritz', 'hennes & mauritz'), name='H&M', kind='merchant', country='SE', what='Kläder', logo_domain='hm.com'
  ),
  DirectoryEntry(patterns=('zalando',), name='Zalando', kind='merchant', country='DE', what='Kläder, näthandel', logo_domain='zalando.se'),
  DirectoryEntry(patterns=('tradera',), name='Tradera', kind='merchant', country='SE', what='Auktioner, näthandel', logo_domain='tradera.com'),
  DirectoryEntry(patterns=('blocket',), name='Blocket', kind='merchant', country='SE', what='Annonser, näthandel', logo_domain='blocket.se'),
  DirectoryEntry(patterns=('vinted',), name='Vinted', kind='merchant', country='LT', what='Begagnat, näthandel', logo_domain='vinted.se'),
  DirectoryEntry(patterns=('temu',), name='Temu', kind='merchant', country='IE', what='Näthandel', logo_domain='temu.com'),
  DirectoryEntry(patterns=('aliexpress',), name='AliExpress', kind='merchant', country='SG', what='Näthandel', logo_domain='aliexpress.com'),
  DirectoryEntry(patterns=('hemtex',), name='Hemtex', kind='merchant', country='SE', what='Hemtextil', logo_domain='hemtex.se'),
  DirectoryEntry(
    patterns=('vistaprint', 'vistaprint b.v', 'vistaprint b.v.'),
    name='Vistaprint',
    kind='merchant',
    country='NL',
    what='Tryck och profilprodukter',
    logo_domain='vistaprint.se',
  ),
  DirectoryEntry(patterns=('printful',), name='Printful', kind='merchant', country='LV', what='Print on demand', logo_domain='printful.com'),
  DirectoryEntry(patterns=('sj', 'sj ab', 'sj app', 'sj.se', 'sj biljetter'), name='SJ', kind='merchant', country='SE', what='Tågresor', logo_domain='sj.se'),
  DirectoryEntry(
    patterns=('sl', 'sl app', 'storstockholms lokaltrafik'), name='SL', kind='merchant', country='SE', what='Kollektivtrafik Stockholm', logo_domain='sl.se'
  ),
  DirectoryEntry(
    patterns=('vasttrafik', 'västtrafik'), name='Västtrafik', kind='merchant', country='SE', what='Kollektivtrafik Göteborg', logo_domain='vasttrafik.se'
  ),
  DirectoryEntry(
    patterns=('skanetrafiken', 'skånetrafiken'),
    name='Skånetrafiken',
    kind='merchant',
    country='SE',
    what='Kollektivtrafik Skåne',
    logo_domain='skanetrafiken.se',
  ),
  DirectoryEntry(patterns=('sas', 'scandinavian airlines', 'sas ab'), name='SAS', kind='merchant', country='SE', what='Flygresor', logo_domain='flysas.com'),
  DirectoryEntry(patterns=('norwegian', 'norwegian air'), name='Norwegian', kind='merchant', country='NO', what='Flygresor', logo_domain='norwegian.com'),
  DirectoryEntry(patterns=('ryanair',), name='Ryanair', kind='merchant', country='IE', what='Flygresor', logo_domain='ryanair.com'),
  DirectoryEntry(patterns=('lufthansa', 'lufthan'), name='Lufthansa', kind='merchant', country='DE', what='Flygresor', logo_domain='lufthansa.com'),
  DirectoryEntry(patterns=('flixbus',), name='FlixBus', kind='merchant', country='DE', what='Bussresor', logo_domain='flixbus.se'),
  DirectoryEntry(
    patterns=('booking.com', 'bkg booking.com', 'bkg hotel at booking', 'hotel at booking.com', 'bkg*booking.com'),
    name='Booking.com',
    kind='merchant',
    country='NL',
    what='Hotellbokning',
    logo_domain='booking.com',
  ),
  DirectoryEntry(patterns=('airbnb',), name='Airbnb', kind='merchant', country='IE', what='Boende', logo_domain='airbnb.com'),
  DirectoryEntry(patterns=('scandic',), name='Scandic', kind='merchant', country='SE', what='Hotell', logo_domain='scandichotels.se'),
  DirectoryEntry(patterns=('uber', 'uber trip', 'uber bv', 'help.uber.com'), name='Uber', kind='merchant', country='NL', what='Taxi', logo_domain='uber.com'),
  DirectoryEntry(
    patterns=('bolt', 'bolt.eu', 'bolt operations'), name='Bolt', kind='merchant', country='EE', what='Taxi och elsparkcyklar', logo_domain='bolt.eu'
  ),
  DirectoryEntry(patterns=('voi', 'voi technology', 'voi se'), name='Voi', kind='merchant', country='SE', what='Elsparkcyklar', logo_domain='voi.com'),
  DirectoryEntry(patterns=('taxi stockholm',), name='Taxi Stockholm', kind='merchant', country='SE', what='Taxi', logo_domain='taxistockholm.se'),
  DirectoryEntry(patterns=('easypark',), name='EasyPark', kind='merchant', country='SE', what='Parkering', logo_domain='easypark.se'),
  DirectoryEntry(patterns=('aimo park', 'aimo'), name='Aimo Park', kind='merchant', country='SE', what='Parkering', logo_domain='aimopark.se'),
  DirectoryEntry(patterns=('q-park', 'qpark'), name='Q-Park', kind='merchant', country='SE', what='Parkering', logo_domain='q-park.se'),
  DirectoryEntry(patterns=('circle k', 'circlek'), name='Circle K', kind='merchant', country='SE', what='Drivmedel', logo_domain='circlek.se'),
  DirectoryEntry(patterns=('preem',), name='Preem', kind='merchant', country='SE', what='Drivmedel', logo_domain='preem.se'),
  DirectoryEntry(patterns=('okq8', 'ok q8'), name='OKQ8', kind='merchant', country='SE', what='Drivmedel', logo_domain='okq8.se'),
  DirectoryEntry(patterns=('st1',), name='St1', kind='merchant', country='SE', what='Drivmedel', logo_domain='st1.se'),
  DirectoryEntry(patterns=('ingo',), name='INGO', kind='merchant', country='SE', what='Drivmedel', logo_domain='ingo.se'),
  DirectoryEntry(
    patterns=('oresundsbron', 'öresundsbron', 'oresundsbron.com'),
    name='Øresundsbron',
    kind='merchant',
    country='DK',
    what='Broavgift',
    logo_domain='oresundsbron.com',
  ),
  DirectoryEntry(patterns=('postnord',), name='PostNord', kind='merchant', country='SE', what='Frakt och porto', logo_domain='postnord.se'),
  DirectoryEntry(patterns=('dhl', 'dhl express', 'dhl freight'), name='DHL', kind='merchant', country='DE', what='Frakt', logo_domain='dhl.com'),
  DirectoryEntry(patterns=('ups',), name='UPS', kind='merchant', country='US', what='Frakt', logo_domain='ups.com'),
  DirectoryEntry(patterns=('fedex',), name='FedEx', kind='merchant', country='US', what='Frakt', logo_domain='fedex.com'),
  DirectoryEntry(patterns=('schenker', 'db schenker'), name='DB Schenker', kind='merchant', country='DE', what='Frakt', logo_domain='dbschenker.com'),
  DirectoryEntry(patterns=('sendify',), name='Sendify', kind='merchant', country='SE', what='Fraktbokning', logo_domain='sendify.se'),
  DirectoryEntry(patterns=('budbee',), name='Budbee', kind='merchant', country='SE', what='Leverans', logo_domain='budbee.com'),
  DirectoryEntry(patterns=('sats',), name='SATS', kind='merchant', country='NO', what='Gym', logo_domain='sats.se'),
  DirectoryEntry(patterns=('actic',), name='Actic', kind='merchant', country='SE', what='Gym', logo_domain='actic.se'),
  DirectoryEntry(patterns=('nordic wellness',), name='Nordic Wellness', kind='merchant', country='SE', what='Gym', logo_domain='nordicwellness.se'),
  DirectoryEntry(
    patterns=('friskis', 'friskis & svettis', 'friskis och svettis'),
    name='Friskis & Svettis',
    kind='merchant',
    country='SE',
    what='Gym',
    logo_domain='friskissvettis.se',
  ),
  DirectoryEntry(
    patterns=('roda korset', 'röda korset'), name='Röda Korset', kind='merchant', country='SE', what='Gåva, hjälporganisation', logo_domain='rodakorset.se'
  ),
)
