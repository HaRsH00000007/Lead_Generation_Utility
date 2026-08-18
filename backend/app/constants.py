"""Enums and keyword vocabularies shared across the pipeline."""

from __future__ import annotations

from enum import Enum


class JobStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class JobStage(str, Enum):
    QUEUED = "QUEUED"
    VALIDATING = "VALIDATING"
    # Search-query / search-URL runs: intent is parsed and sources are chosen
    # before anything is fetched.
    PARSING_INTENT = "PARSING_INTENT"
    EXPANDING_QUERY = "EXPANDING_QUERY"
    SELECTING_SOURCES = "SELECTING_SOURCES"
    SCANNING_SOURCES = "SCANNING_SOURCES"
    RESOLVING_PROFILES = "RESOLVING_PROFILES"
    FETCHING_SOURCE = "FETCHING_SOURCE"
    ANALYZING_SOURCE = "ANALYZING_SOURCE"
    DISCOVERING_LINKS = "DISCOVERING_LINKS"
    RESOLVING_DOMAINS = "RESOLVING_DOMAINS"
    CRAWLING = "CRAWLING"
    EXTRACTING = "EXTRACTING"
    NORMALIZING = "NORMALIZING"
    SCORING = "SCORING"
    STORING = "STORING"
    DONE = "DONE"


class SourceType(str, Enum):
    SEARCH_RESULTS = "SEARCH_RESULTS"
    DIRECTORY = "DIRECTORY"
    COMPANY_LISTING = "COMPANY_LISTING"
    COMPANY_WEBSITE = "COMPANY_WEBSITE"
    PROFESSIONAL_LISTING = "PROFESSIONAL_LISTING"
    UNKNOWN = "UNKNOWN"


class FetchStatus(str, Enum):
    OK = "OK"
    DNS_ERROR = "DNS_ERROR"
    TLS_ERROR = "TLS_ERROR"
    TIMEOUT = "TIMEOUT"
    HTTP_403 = "HTTP_403"
    HTTP_404 = "HTTP_404"
    HTTP_429 = "HTTP_429"
    HTTP_4XX = "HTTP_4XX"
    HTTP_5XX = "HTTP_5XX"
    ROBOTS_BLOCKED = "ROBOTS_BLOCKED"
    NON_HTML = "NON_HTML"
    CONTENT_TOO_LARGE = "CONTENT_TOO_LARGE"
    PARSING_ERROR = "PARSING_ERROR"
    BLOCKED = "BLOCKED"
    JS_REQUIRED = "JS_REQUIRED"
    SSRF_BLOCKED = "SSRF_BLOCKED"
    CONNECTION_ERROR = "CONNECTION_ERROR"
    TOO_MANY_REDIRECTS = "TOO_MANY_REDIRECTS"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


class DomainStatus(str, Enum):
    DISCOVERED = "DISCOVERED"
    QUEUED = "QUEUED"
    CRAWLING = "CRAWLING"
    CRAWLED = "CRAWLED"
    SKIPPED_IRRELEVANT = "SKIPPED_IRRELEVANT"
    SKIPPED_BUDGET = "SKIPPED_BUDGET"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"


class EmailType(str, Enum):
    PERSONAL_BUSINESS = "PERSONAL_BUSINESS"
    ROLE = "ROLE"
    UNKNOWN = "UNKNOWN"


class ExtractionMethod(str, Enum):
    MAILTO = "mailto"
    TEXT = "text"
    ATTRIBUTE = "attribute"
    JSON_LD = "json_ld"
    MICRODATA = "microdata"
    OBFUSCATED_TEXT = "obfuscated_text"
    META = "meta"
    INFERRED = "inferred"


class LinkType(str, Enum):
    COMPANY_WEBSITE = "COMPANY_WEBSITE"
    CONTACT = "CONTACT"
    ABOUT = "ABOUT"
    TEAM = "TEAM"
    PEOPLE = "PEOPLE"
    PROFILE = "PROFILE"
    LOCATIONS = "LOCATIONS"
    LISTING = "LISTING"
    PAGINATION = "PAGINATION"
    SOCIAL = "SOCIAL"
    IRRELEVANT = "IRRELEVANT"
    UNKNOWN = "UNKNOWN"


# --------------------------------------------------------------------------
# Page-path vocabularies. Order inside each tuple is not significant; the
# weights live in links.py.
# --------------------------------------------------------------------------

CONTACT_TOKENS = (
    "contact", "contact-us", "contactus", "kontakt", "contacto",
    "get-in-touch", "reach-us", "enquiry", "inquiry", "connect",
)

ABOUT_TOKENS = (
    "about", "about-us", "aboutus", "who-we-are", "our-story", "firm",
    "overview", "company",
)

TEAM_TOKENS = (
    "team", "our-team", "meet-the-team", "people", "our-people", "staff",
    "professionals", "attorneys", "attorney", "lawyers", "lawyer",
    "leadership", "partners", "management", "founders", "directors",
    "physicians", "doctors", "agents", "advisors", "consultants",
    "practitioners", "experts", "our-firm", "bios", "biographies",
)

PROFILE_TOKENS = (
    "profile", "bio", "member", "attorney-profile", "our-team",
    "team-member", "person", "staff-member", "listing", "business",
)

LOCATION_TOKENS = (
    "location", "locations", "office", "offices", "branches", "find-us",
    "directions", "our-offices",
)

# Paths that never contain leads and cost budget.
IRRELEVANT_PATH_TOKENS = (
    "login", "signin", "sign-in", "signup", "sign-up", "register",
    "logout", "password", "account", "cart", "checkout", "basket",
    "privacy", "terms", "tos", "legal-notice", "disclaimer", "cookie",
    "sitemap.xml", "feed", "rss", "atom", "wp-json", "wp-admin",
    "wp-login", "xmlrpc", "careers", "jobs", "job-openings", "vacancies",
    "apply", "donate", "shop", "store", "product", "pricing", "cdn-cgi",
    "search?", "tag/", "category/feed", "comment", "reply", "share",
    "print", "amp/", "calendar", "event-registration", "webinar-signup",
)

# Extensions we must never fetch.
BINARY_EXTENSIONS = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".bmp",
    ".tiff", ".avif", ".css", ".js", ".mjs", ".json", ".xml", ".rss",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip",
    ".rar", ".7z", ".tar", ".gz", ".mp3", ".mp4", ".avi", ".mov", ".wmv",
    ".woff", ".woff2", ".ttf", ".eot", ".otf", ".exe", ".dmg", ".apk",
)

SOCIAL_DOMAINS = {
    "linkedin.com": "linkedin_url",
    "facebook.com": "facebook_url",
    "fb.com": "facebook_url",
    "instagram.com": "instagram_url",
    "twitter.com": "x_url",
    "x.com": "x_url",
    "youtube.com": "youtube_url",
    "youtu.be": "youtube_url",
    "tiktok.com": "tiktok_url",
    "pinterest.com": "pinterest_url",
}

# Aggregators, CDNs and platforms that are never "the company's own site".
NON_COMPANY_DOMAINS = {
    "google.com", "google.co.uk", "google.ca", "googleusercontent.com",
    "gstatic.com", "googleapis.com", "youtube.com", "youtu.be",
    "facebook.com", "fb.com", "instagram.com", "twitter.com", "x.com",
    "linkedin.com", "pinterest.com", "tiktok.com", "reddit.com",
    "wikipedia.org", "wikimedia.org", "amazon.com", "ebay.com",
    "apple.com", "microsoft.com", "bing.com", "yahoo.com", "duckduckgo.com",
    "w3.org", "schema.org", "gravatar.com", "wp.com", "wordpress.com",
    "cloudflare.com", "jsdelivr.net", "unpkg.com", "bootstrapcdn.com",
    "fontawesome.com", "googletagmanager.com", "google-analytics.com",
    "doubleclick.net", "adservice.google.com", "gmail.com",
    "goo.gl", "bit.ly", "t.co", "archive.org", "medium.com",
    "blogspot.com", "tumblr.com", "vimeo.com", "flickr.com",
    "eventbrite.com", "meetup.com", "glassdoor.com", "indeed.com",
    "crunchbase.com", "bloomberg.com", "forbes.com",

    # Website infrastructure: accessibility widgets, booking tools, chat,
    # analytics, CMS platforms and the agencies that build sites. These are
    # linked from footers everywhere and are never the prospect.
    "userway.org", "accessibe.com", "audioeye.com", "siteimprove.com",
    "acuityscheduling.com", "calendly.com", "squareup.com", "stripe.com",
    "paypal.com", "mailchimp.com", "constantcontact.com", "hubspot.com",
    "salesforce.com", "zendesk.com", "intercom.com", "drift.com",
    "livechat.com", "tawk.to", "podium.com", "birdeye.com",
    "nuvew.com", "lawlytics.com", "findlaw.com", "scorpion.co",
    "justia.com", "consultwebs.com", "rocketmatter.com", "clio.com",
    "cookiebot.com", "onetrust.com", "trustarc.com", "termly.io",
    "wpengine.com", "kinsta.com", "siteground.com", "bluehost.com",
    "hostgator.com", "godaddy.com", "namecheap.com", "cloudflare.net",
    "recaptcha.net", "gravatar.com", "typekit.net", "fontawesome.com",
    "jquery.com", "getbootstrap.com", "adobe.com", "issuu.com",
    "vimeo.com", "soundcloud.com", "spotify.com", "buzzsprout.com",

    # Legal/professional aggregators. Following a link INTO another directory
    # and harvesting it produces large volumes of off-target records; if the
    # user wants one of these, they can paste it as the source themselves.
    "avvo.com", "martindale.com", "lawyers.com", "superlawyers.com",
    "bestlawyers.com", "expertise.com", "lawyerlegion.com", "nolo.com",
    "lexology.com", "jdsupra.com", "law360.com", "chambers.com",
    "legal500.com", "thomsonreuters.com", "lexisnexis.com", "westlaw.com",
    "healthgrades.com", "zocdoc.com", "vitals.com", "webmd.com",
    "yelp.com", "yellowpages.com", "bbb.org", "thumbtack.com",
    "angi.com", "houzz.com", "trustpilot.com", "clutch.co",
    "zillow.com", "realtor.com", "trulia.com", "redfin.com",
    "tripadvisor.com", "opentable.com", "manta.com", "dnb.com",
}

FREE_EMAIL_PROVIDERS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.co.in",
    "hotmail.com", "hotmail.co.uk", "outlook.com", "live.com", "msn.com",
    "aol.com", "icloud.com", "me.com", "mac.com", "gmx.com", "gmx.de",
    "mail.com", "zoho.com", "yandex.com", "yandex.ru", "protonmail.com",
    "proton.me", "tutanota.com", "fastmail.com", "hushmail.com",
    "rediffmail.com", "comcast.net", "verizon.net", "att.net", "sbcglobal.net",
    "bellsouth.net", "cox.net", "charter.net", "earthlink.net", "juno.com",
    "rocketmail.com", "ymail.com", "inbox.com", "mail.ru", "qq.com",
    "163.com", "126.com", "naver.com", "web.de", "t-online.de",
}

DISPOSABLE_EMAIL_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com",
    "temp-mail.org", "throwawaymail.com", "yopmail.com", "trashmail.com",
    "sharklasers.com", "getnada.com", "maildrop.cc", "dispostable.com",
    "fakeinbox.com", "mytemp.email", "emailondeck.com", "spam4.me",
    "grr.la", "guerrillamailblock.com", "mailnesia.com", "tempinbox.com",
}

# Local parts that mean "a department", not "a person".
ROLE_LOCAL_PARTS = {
    "info", "contact", "hello", "hi", "sales", "support", "help",
    "admin", "administrator", "office", "mail", "email", "enquiries",
    "enquiry", "inquiries", "inquiry", "team", "service", "services",
    "customerservice", "customercare", "care", "billing", "accounts",
    "accounting", "finance", "invoice", "invoices", "hr", "jobs",
    "careers", "recruitment", "recruiting", "press", "media", "pr",
    "marketing", "webmaster", "postmaster", "hostmaster", "abuse",
    "noreply", "no-reply", "donotreply", "do-not-reply", "bounce",
    "newsletter", "subscribe", "unsubscribe", "legal", "privacy",
    "compliance", "security", "reception", "frontdesk", "front-desk",
    "appointments", "booking", "bookings", "reservations", "orders",
    "shop", "store", "general", "main", "welcome", "ask", "questions",
    "clientservices", "intake", "newclients", "consultation", "consult",
    # Department mailboxes. These are real, contactable and worth keeping -
    # they are simply not a named person, so they must classify as ROLE.
    "insurance", "claims", "membership", "memberships", "education",
    "events", "training", "benefits", "advertising", "sponsorship",
    "sponsorships", "partnerships", "operations", "helpdesk", "servicedesk",
    "customersuccess", "success", "onboarding", "renewals", "quotes",
    "quote", "estimates", "estimating", "scheduling", "dispatch",
    "records", "registrar", "admissions", "enrollment", "alumni",
    "donations", "giving", "volunteers", "purchasing", "procurement",
    "vendors", "suppliers", "logistics", "shipping", "returns", "refunds",
    "payments", "payroll", "collections", "underwriting", "leasing",
    "rentals", "maintenance", "facilities", "safety",
}

# Addresses that are technical noise rather than leads.
JUNK_EMAIL_LOCAL_PARTS = {
    "example", "test", "testing", "user", "username", "your", "youremail",
    "yourname", "name", "someone", "somebody", "sentry", "wordpress",
    "no-reply", "noreply", "donotreply",
}

JUNK_EMAIL_DOMAINS = {
    "example.com", "example.org", "example.net", "domain.com", "yourdomain.com",
    "email.com", "test.com", "sentry.io", "wixpress.com", "sentry-next.wixpress.com",
    "godaddy.com", "squarespace.com", "wix.com", "shopify.com",
    "2x.png", "3x.png", "1x.png",
}

JOB_TITLE_KEYWORDS = (
    "attorney", "lawyer", "counsel", "solicitor", "barrister", "advocate",
    "partner", "managing partner", "senior partner", "associate",
    "of counsel", "paralegal", "esq", "esquire",
    "ceo", "cfo", "coo", "cto", "cmo", "cio", "chro", "cro",
    "chief executive", "chief financial", "chief operating",
    "chief technology", "chief marketing", "chief",
    "president", "vice president", "vp", "svp", "evp",
    "founder", "co-founder", "cofounder", "owner", "proprietor",
    "director", "managing director", "executive director", "board member",
    "manager", "general manager", "head of", "lead", "principal",
    "supervisor", "coordinator", "administrator", "officer",
    "consultant", "advisor", "adviser", "specialist", "analyst",
    "engineer", "architect", "designer", "developer",
    "doctor", "dr.", "physician", "surgeon", "dentist", "therapist",
    "nurse", "practitioner", "psychologist", "psychiatrist",
    "accountant", "cpa", "auditor", "bookkeeper", "controller",
    "agent", "broker", "realtor", "underwriter", "adjuster",
    "professor", "instructor", "teacher", "dean", "principal",
    "secretary", "treasurer", "chairman", "chairwoman", "chairperson",
    "chair", "trustee", "executive", "representative", "sales",
)

# Words that look like names but are page furniture.
NAME_STOPWORDS = {
    "contact", "about", "home", "team", "services", "service", "practice",
    "practices", "areas", "menu", "search", "login", "sign", "read", "more",
    "learn", "click", "here", "page", "site", "website", "email", "phone",
    "call", "us", "we", "our", "your", "the", "and", "for", "with", "get",
    "free", "now", "today", "new", "view", "all", "see", "find", "law",
    "firm", "group", "office", "offices", "location", "locations", "news",
    "blog", "privacy", "policy", "terms", "conditions", "copyright",
    "reserved", "rights", "skip", "content", "navigation", "toggle",
    "close", "open", "next", "previous", "back", "top", "share", "follow",
    "subscribe", "newsletter", "download", "submit", "send", "message",
    "request", "consultation", "appointment", "schedule", "book", "start",
    "español", "english", "language", "accessibility", "sitemap",
    "google", "facebook", "twitter", "linkedin", "instagram", "youtube",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
    "sunday", "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
    # CMS/theme furniture. Page builders emit these as visible headings, and
    # without them strings like "Summary Block" read as a person's name.
    "summary", "block", "section", "widget", "header", "footer", "sidebar",
    "column", "container", "module", "gallery", "slider", "carousel",
    "banner", "wrapper", "layout", "grid", "panel", "accordion", "modal",
    "popup", "overlay", "embed", "iframe", "placeholder", "lorem", "ipsum",
    "untitled", "default", "template", "sample", "example", "demo", "test",
    "learn", "more", "details", "info", "overview", "resources", "support",
    "members", "member", "events", "event", "programs", "program", "board",
    "committee", "chapter", "division", "awards", "award", "donate",
    "volunteer", "sponsor", "sponsors", "partners", "partner", "join",
    "renew", "register", "registration", "login", "logout", "account",
    "cart", "checkout", "shop", "store", "products", "product", "pricing",
    "plans", "features", "solutions", "industries", "customers", "clients",
    "testimonials", "reviews", "faq", "faqs", "help", "guide", "guides",
    "webinar", "webinars", "podcast", "ebook", "whitepaper", "case",
    "study", "studies", "article", "articles", "post", "posts", "story",
    "stories", "press", "release", "releases", "media", "gallery",
    "featured", "latest", "recent", "popular", "trending", "upcoming",
    "archive", "categories", "category", "tags", "tag", "search",
    # Lorem-ipsum filler shipped by unfinished themes.
    "lorem", "ipsum", "dolor", "amet", "consectetur", "adipiscing", "elit",
    "aenean", "nunc", "vitae", "etiam", "curabitur", "praesent", "quisque",
    "vestibulum", "donec", "mauris", "fusce", "integer", "morbi", "nulla",
    "proin", "suspendisse", "phasellus", "cras", "duis", "sed", "tempor",
    "magna", "aliqua", "commodo", "ligula", "eget", "massa", "sodales",
}

NAME_PREFIXES = {"mr", "mrs", "ms", "miss", "dr", "prof", "hon", "rev", "sir", "atty"}
NAME_SUFFIXES = {
    "jr", "sr", "ii", "iii", "iv", "v", "esq", "esquire", "phd", "md", "jd",
    "cpa", "mba", "llm", "dds", "dmd", "rn", "pe", "aia", "cfa", "cfp",
}

# Common multi-part public suffixes. Not the full PSL - a curated set that
# covers the registrars we actually meet - but it makes domain normalisation
# deterministic and offline-safe.
MULTI_PART_SUFFIXES = {
    "co.uk", "org.uk", "me.uk", "ltd.uk", "plc.uk", "net.uk", "sch.uk",
    "ac.uk", "gov.uk", "nhs.uk", "police.uk", "mod.uk",
    "com.au", "net.au", "org.au", "edu.au", "gov.au", "asn.au", "id.au",
    "co.nz", "net.nz", "org.nz", "govt.nz", "ac.nz", "school.nz",
    "co.za", "org.za", "net.za", "gov.za", "ac.za", "web.za",
    "co.in", "net.in", "org.in", "firm.in", "gen.in", "ind.in", "gov.in",
    "ac.in", "edu.in", "res.in",
    "com.br", "net.br", "org.br", "gov.br", "edu.br", "adv.br",
    "com.mx", "org.mx", "net.mx", "edu.mx", "gob.mx",
    "com.ar", "net.ar", "org.ar", "gov.ar", "edu.ar",
    "com.sg", "net.sg", "org.sg", "edu.sg", "gov.sg",
    "com.my", "net.my", "org.my", "edu.my", "gov.my",
    "com.hk", "net.hk", "org.hk", "edu.hk", "gov.hk",
    "com.tw", "net.tw", "org.tw", "edu.tw", "gov.tw",
    "co.jp", "or.jp", "ne.jp", "ac.jp", "go.jp", "lg.jp",
    "co.kr", "or.kr", "ne.kr", "re.kr", "go.kr", "ac.kr",
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
    "com.tr", "net.tr", "org.tr", "gov.tr", "edu.tr",
    "com.pl", "net.pl", "org.pl", "gov.pl", "edu.pl",
    "co.il", "org.il", "net.il", "ac.il", "gov.il",
    "com.ph", "net.ph", "org.ph", "gov.ph", "edu.ph",
    "co.th", "in.th", "ac.th", "go.th", "or.th",
    "com.vn", "net.vn", "org.vn", "gov.vn", "edu.vn",
    "com.pk", "net.pk", "org.pk", "gov.pk", "edu.pk",
    "com.ng", "org.ng", "net.ng", "gov.ng", "edu.ng",
    "com.eg", "org.eg", "net.eg", "gov.eg", "edu.eg",
    "com.sa", "net.sa", "org.sa", "gov.sa", "edu.sa",
    "co.id", "or.id", "ac.id", "go.id", "web.id",
    "com.co", "net.co", "org.co", "gov.co", "edu.co",
    "com.pe", "com.ec", "com.uy", "com.ve", "com.do", "com.gt",
    "co.ke", "or.ke", "ac.ke", "go.ke",
    "com.ua", "net.ua", "org.ua", "gov.ua", "edu.ua", "kiev.ua",
    "com.ru", "net.ru", "org.ru", "spb.ru", "msk.ru",
    "co.at", "or.at", "ac.at", "gv.at",
    "com.es", "org.es", "nom.es", "gob.es", "edu.es",
    "com.pt", "org.pt", "net.pt", "gov.pt", "edu.pt",
    "com.gr", "net.gr", "org.gr", "gov.gr", "edu.gr",
    "co.hu", "com.hr", "com.cy", "com.mt", "com.ro",
    "co.ca", "gc.ca", "qc.ca", "on.ca", "ab.ca", "bc.ca",
}

# Free hosting platforms: the registrable domain is shared by many companies,
# so "the domain" is not a company identity there.
SHARED_HOSTING_SUFFIXES = (
    "wixsite.com", "squarespace.com", "weebly.com", "wordpress.com",
    "blogspot.com", "godaddysites.com", "webnode.com", "jimdosite.com",
    "business.site", "netlify.app", "vercel.app", "github.io",
    "myshopify.com", "square.site", "sites.google.com", "wordpress.org",
)
