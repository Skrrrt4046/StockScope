# -*- coding: utf-8 -*-
"""Generate StockScope_Caching_Reference.docx — a detailed, human-readable
reference of every cached feature in the app.

This script is the SOURCE OF TRUTH for that Word document: to update the doc,
edit the content here and re-run it — do NOT hand-edit the .docx.

    pip install python-docx          # one-time (dev/doc tool, not a runtime dep)
    python build_caching_doc.py      # regenerates StockScope_Caching_Reference.docx

Keep this in sync with the caching documentation in CLAUDE.md (layout entry for
cache.py + "Things NOT to do" #3). Whenever caching behaviour changes (a new
cached endpoint, a TTL change, a new/removed probe, etc.), update BOTH CLAUDE.md
and this script, then re-run it.
"""
import os
from docx import Document
from docx.shared import Pt, RGBColor, Inches
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml.ns import qn
from docx.oxml import OxmlElement

ACCENT      = RGBColor(0x1F, 0x4E, 0x79)
HEADER_FILL = "1F4E79"
ZEBRA       = "EEF3F8"
MUTED       = RGBColor(0x55, 0x55, 0x55)

doc = Document()

# Page setup: US Letter, 1" margins
sec = doc.sections[0]
sec.page_width  = Inches(8.5)
sec.page_height = Inches(11)
sec.top_margin = sec.bottom_margin = sec.left_margin = sec.right_margin = Inches(1)

# Fonts
normal = doc.styles['Normal']
normal.font.name = 'Arial'
normal.font.size = Pt(10.5)
for hs, sz in [('Title', 26), ('Heading 1', 16), ('Heading 2', 13), ('Heading 3', 11.5)]:
    st = doc.styles[hs]
    st.font.name = 'Arial'
    st.font.size = Pt(sz)
    if hs != 'Title':
        st.font.color.rgb = ACCENT
        st.font.bold = True


def shade(cell, fill):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement('w:shd')
    shd.set(qn('w:val'), 'clear'); shd.set(qn('w:color'), 'auto'); shd.set(qn('w:fill'), fill)
    tcPr.append(shd)


def set_cell(cell, text, bold=False, white=False, size=9.5, fill=None, color=None):
    cell.text = ''
    p = cell.paragraphs[0]
    p.paragraph_format.space_after = Pt(2)
    p.paragraph_format.space_before = Pt(2)
    run = p.add_run(text)
    run.font.name = 'Arial'; run.font.size = Pt(size); run.bold = bold
    if white:
        run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
    elif color:
        run.font.color.rgb = color
    if fill:
        shade(cell, fill)


def add_table(headers, rows, widths):
    t = doc.add_table(rows=1, cols=len(headers))
    t.style = 'Table Grid'
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    t.autofit = False
    for i, h in enumerate(headers):
        set_cell(t.rows[0].cells[i], h, bold=True, white=True, fill=HEADER_FILL, size=9.5)
    for ri, row in enumerate(rows):
        cells = t.add_row().cells
        for i, val in enumerate(row):
            set_cell(cells[i], val, size=9.5, fill=(ZEBRA if ri % 2 == 0 else None))
    for i, w in enumerate(widths):
        for row in t.rows:
            row.cells[i].width = Inches(w)
    doc.add_paragraph().paragraph_format.space_after = Pt(6)
    return t


def body(text, italic=False, space=6):
    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(space)
    r = p.add_run(text); r.italic = italic
    if italic:
        r.font.color.rgb = MUTED
    return p


def bullet(text):
    p = doc.add_paragraph(style='List Bullet')
    p.paragraph_format.space_after = Pt(3)
    p.add_run(text)
    return p


def add_toc():
    p = doc.add_paragraph()
    run = p.add_run()
    f1 = OxmlElement('w:fldChar'); f1.set(qn('w:fldCharType'), 'begin')
    instr = OxmlElement('w:instrText'); instr.set(qn('xml:space'), 'preserve')
    instr.text = 'TOC \\o "1-2" \\h \\z \\u'
    f2 = OxmlElement('w:fldChar'); f2.set(qn('w:fldCharType'), 'separate')
    tt = OxmlElement('w:t'); tt.text = "Right-click here and choose “Update Field” to build the contents."
    f3 = OxmlElement('w:fldChar'); f3.set(qn('w:fldCharType'), 'end')
    for el in (f1, instr, f2, tt, f3):
        run._r.append(el)


def page_footer():
    p = doc.sections[0].footer.paragraphs[0]
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.add_run("StockScope — Caching Reference   ·   Page ").font.size = Pt(8)
    r = p.add_run()
    b = OxmlElement('w:fldChar'); b.set(qn('w:fldCharType'), 'begin')
    i = OxmlElement('w:instrText'); i.set(qn('xml:space'), 'preserve'); i.text = 'PAGE'
    e = OxmlElement('w:fldChar'); e.set(qn('w:fldCharType'), 'end')
    for el in (b, i, e):
        r._r.append(el)
    r.font.size = Pt(8)


# ============================================================ TITLE
doc.add_heading('StockScope — Caching Reference', level=0)
sub = doc.add_paragraph()
sr = sub.add_run('Every cached feature: where it appears, how long it lives on Redis, '
                 'how it updates, and whether a probe is involved.')
sr.italic = True; sr.font.size = Pt(11); sr.font.color.rgb = MUTED
page_footer()

# ============================================================ OVERVIEW
doc.add_heading('1. Overview', level=1)
body('StockScope caches expensive, identical-across-users data in a shared Redis store '
     '(the cache.py layer) so that the app’s worker processes and its users don’t '
     'repeatedly refetch the same information from Financial Modeling Prep (FMP) or from '
     'Claude. Caching is reserved for data that is (a) the same for every user and '
     '(b) expensive or quota-consuming to refetch.')
body('Two refresh models are used throughout:')
bullet('Time-based (TTL): the entry simply expires after a set duration and is rebuilt on '
       'the next load. Used where data changes on a slow, predictable cadence.')
bullet('Event-driven (probe): a tiny one-row “probe” call detects whether new data '
       'exists (a new grade, price target, filing, or reported period). When it does, the '
       'cache key “rolls” and the data is refetched on the very next load — so users '
       'see new information immediately rather than waiting for a timer.')
body('Key safety property: if Redis is unavailable, every cache transparently degrades to a '
     'direct fetch — the app behaves identically, just without the speed-up. A failed fetch '
     '(an error, timeout, or no data) is never cached, so it is retried on the next load.')

# ============================================================ TERMS
doc.add_heading('2. How to read this document', level=1)
bullet('Cached for — how long the entry survives on Redis before it expires (or, for '
       'probe-keyed entries, how long it lives while the underlying data is unchanged).')
bullet('Probe — whether a small detector call runs to spot new data. “Yes” means new '
       'information shows up immediately; “No” means the entry waits for its timer.')
bullet('Roll / rolls — the cache key changes (because the data it is keyed to changed), '
       'which forces a fresh fetch and replaces the old entry.')
bullet('End of Eastern day — the entry expires at the next midnight US/Eastern, so '
       'everything cached during a given Eastern day refreshes the following day.')
bullet('180 days is effectively “until the thing it is keyed to changes” — these entries '
       'are event-driven via a probe; the long duration is only a backstop.')

# ============================================================ HOME DASHBOARD
doc.add_heading('3. Home Page (Market Dashboard)', level=1)
body('The screen shown before any ticker is searched: index strip, AI market brief, '
     'sector performance, top movers, market headlines, and the week’s earnings + '
     'economic calendars. All of it is market-wide (identical for every user), so every '
     'section is cached; the live sections use short timers so the page tracks the '
     'trading day.')
add_table(
    ['Feature', 'Cached for', 'Probe', 'How it updates'],
    [
        ['Index strip (S&P 500, Nasdaq, Dow, Russell 2000, VIX, 10-Yr Yield)', '2 minutes', 'No',
         'One /batch-quote call shared by every user (mkt:indexes). The 10-Yr tile is the ^TNX yield index, shown in percent.'],
        ['Sector Performance (diverging bars)', '2 minutes', 'No',
         'Sector-performance snapshot for the most recent trading day — the builder walks back over weekends/holidays until a session answers — averaged across exchanges (mkt:sectors).'],
        ['Top Movers (Gainers / Losers / Most Active tabs)', '2 minutes', 'No',
         'NOT FMP’s raw biggest-gainers lists (those are full-market and dominated by penny stocks / leveraged ETFs). Instead a junk-free universe — every actively-traded US common stock >= $1B market cap, ETFs and funds excluded, via /company-screener (mkt:mover-universe, ~2,600 names, cached to end of the Eastern day) — is quoted in parallel and ranked by today’s move: gainers/losers by change % (with a $10M day dollar-volume floor), most-active by dollar volume. 8 rows per tab (mkt:movers, 2 min).'],
        ['Top Movers universe (the ranking pool)', 'End of Eastern day', 'No',
         'One /company-screener call defining the universe above. Cached daily since membership drifts slowly, and warmed in a startup thread so the first dashboard load of the day doesn’t pay the ~10s screener cost (mkt:mover-universe).'],
        ['Market Headlines', '2 minutes', 'No',
         'Latest general market news, deduplicated by title (mkt:news).'],
        ['Earnings This Week', 'End of Eastern day', 'No',
         'The global earnings calendar (today through +6 days) filtered to US major-exchange listings, ranked by market cap via chunked batch-quote calls; the top 30 are shown grouped by day. Part of the mkt:calendar bundle, which also keeps a process-local daily memo so a no-Redis dev box doesn’t rebuild it per visit.'],
        ['Economic Calendar', 'End of Eastern day', 'No',
         'US economic events for the same window, high-impact only (padded with medium-impact when the week is sparse), same-timestamp duplicate names collapsed. Shares the mkt:calendar bundle.'],
        ['Earnings This Week — ticker lookup box', 'End of Eastern day', 'No',
         'A search box on the Earnings card: type any ticker to see its NEXT scheduled earnings date (the soonest report whose actuals aren’t in yet, from /earnings). Cached per ticker (next-earnings:{ticker}); a "nothing scheduled" answer is cached too, a failed fetch is not. Independent of the weekly calendar above — it works for any ticker, not just this week’s reporters.'],
        ['AI Market Brief (Claude bullets)', '2 minutes', 'No',
         'Claude summarizes the cached overview pieces (indexes, sectors, movers, headlines, calendar) into 4-6 sentiment-tagged bullets (mkt:ai-summary). Single-flight, so the whole user base costs at most ~30 Claude calls per hour; the card hides itself when Claude is unavailable.'],
    ],
    [1.9, 0.95, 0.7, 2.95])

# ============================================================ MAIN PAGE
doc.add_heading('4. Main Stock Page', level=1)
body('The primary research page shown when you look up a ticker.')
add_table(
    ['Feature', 'Cached for', 'Probe', 'How it updates'],
    [
        ['Analyst Consensus (buy/hold/sell gauge + tally)', '180 days', 'Yes — grade probe',
         'Keyed on the latest grade; refetches only when a new analyst grade is published. Source: /grades-consensus via _recommendations_fmp.'],
        ['Price Target (avg / high / low fan chart)', '180 days', 'Yes — price-target probe',
         'Keyed on the latest price target; refetches only when a new price target is published. Source: /price-target-consensus via _targets_fmp.'],
        ['Institutional Activity (section summary: ownership %, holders, flow)', '12 hours', 'No',
         'Most-recent-quarter 13F summary, rebuilt every 12h to catch late filings and the quarterly roll. Source: _institutional_fmp.'],
        ['Quote (live price)', 'Not cached', '—',
         'Real-time; fetched fresh on every load (beyond the 5-second burst cache).'],
        ['Company Profile, Key Statistics (TTM)', 'Not cached', '—',
         'Fetched fresh on every load — deliberately kept live.'],
    ],
    [1.9, 0.9, 1.0, 2.7])

# ============================================================ FUNDAMENTALS
doc.add_heading('5. View Fundamentals Page', level=1)
body('Opened from the “View Fundamentals” button. Three caching tiers plus live data.')
add_table(
    ['Feature', 'Cached for', 'Probe', 'How it updates'],
    [
        ['Income Statement, Balance Sheet, Cash Flow Statement (annual + quarter)', '180 days', 'Yes — period probe',
         'Keyed per ticker + statement + reported period. A new quarterly/annual filing rolls the period tag, so all seven statement/growth fetches refetch entirely. Old-period data is never reused.'],
        ['Year-over-Year Growth', '180 days', 'Yes — period probe (shared)',
         'Shares the same period tag as the statements, so it rolls together with them when a new period is filed.'],
        ['Recent Insider Activity (preview on page)', 'End of Eastern day', 'No',
         'Page-0 of the per-symbol insider-trading search (100 raw filings). The frontend filters to open-market purchases/sales and shows the most recent. Reset at midnight ET.'],
        ['Insider Activity — “View All” page', 'End of Eastern day', 'No',
         'Separate full-screen page. Paginates the per-symbol search up to 1000 raw filings, filters to open-market purchases (P) and sales (S) only — awards, option exercises, tax-withholding and gifts excluded — and sorts newest-first, all server-side. Reset at midnight ET.'],
        ['Key Executives', 'End of Eastern day', 'No', 'Daily reset.'],
        ['Stock Splits', 'End of Eastern day', 'No', 'Daily reset.'],
        ['Recent Dividends', 'End of Eastern day', 'No', 'Daily reset.'],
        ['Company Description (Claude-formatted)', 'End of Eastern day', 'No',
         'Paid Claude call cached per ticker; reset daily. Falls back to the raw FMP description if Claude is unavailable.'],
        ['Earnings Transcript Summary (Claude)', '180 days', 'No',
         'Keyed per ticker + call date. A new earnings call (new date) produces a fresh summary; a given call’s transcript is immutable. The date comes from the transcript-dates lookup, not a probe.'],
        ['Company Profile, Key Statistics (TTM), Enterprise Values', 'Not cached', '—',
         'Fetched fresh on every load — deliberately kept live.'],
    ],
    [1.9, 0.95, 1.05, 2.6])

# ============================================================ ANALYST ACTIVITY
doc.add_heading('6. Analyst Activity Page', level=1)
body('Opened from the “Analyst Activity” button. Every section is cached; nothing on this '
     'page is fetched live. All sections use a 180-day backstop TTL and roll via probes.')
add_table(
    ['Feature', 'Cached for', 'Probe', 'How it updates'],
    [
        ['Recent Grades', '180 days', 'Yes — grade probe',
         'Rolls when a new grade is published (newest added; oldest beyond the 40-row limit drops off).'],
        ['Rating History (consensus time series)', '180 days', 'Yes — grade probe (shared)',
         'Shares the grade tag, so it rolls together with Recent Grades on a new grade.'],
        ['Recent Price Targets', '180 days', 'Yes — price-target probe',
         'Rolls when a new price target is published.'],
        ['Price Target Summary (by period)', '180 days', 'Yes — price-target probe (shared)',
         'Rolls when a new price target is published.'],
        ['Consensus (rating tally tiles)', '180 days', 'Yes — both probes',
         'Keyed on the grade tag + price-target tag; rolls on a new grade OR a new price target.'],
        ['Price-target consensus tiles (Avg / Range / Median / # Analysts)', '180 days', 'Yes — price-target probe',
         'Rolls when a new price target is published, in lockstep with Recent Price Targets and the Summary.'],
    ],
    [1.9, 0.9, 1.15, 2.55])

# ============================================================ VIEW ACTIVITY
doc.add_heading('7. View Activity Page (Institutional History)', level=1)
body('Opened from the “View Activity” button on the Institutional Activity card. Shows '
     'recent transactions, major holders, a per-holder ownership chart, a Total Institutional '
     'Shares Held bar chart, a Historical Put/Call ratio chart, and Overview tiles — all across '
     'the last 20 quarters (5 years) of 13F data. Each quarter is cached under its own key, so a '
     'new quarter is incremental, not a full reload.')
add_table(
    ['Feature', 'Cached for', 'Probe', 'How it updates'],
    [
        ['Closed quarters (the older ~18 of the 20-quarter history)', '90 days', 'No',
         'Immutable once filed. One cache key per (ticker, quarter). A new quarter enters via the date window as a brand-new key (one incremental fetch) and the oldest drops out. The 90-day timer is absolute — reads do not extend it.'],
        ['Newest 2 quarters (still receiving 13F filings)', 'Frozen per filing state (~90d backstop)', 'Yes — filing-state probe',
         'Probe-keyed on the institution count + size (symbol-positions-summary). A new or amended 13F filing rolls the key, so new data appears on the very next load — no waiting for a timer. Falls back to a 12-hour refresh if the probe is unavailable.'],
        ['Newest-quarter “last-good” fallback', '90 days', 'No (companion to the probe)',
         'Because the probe key rolls on every new/amended filing, each recent quarter is re-fetched cold often; if that fetch transiently fails (timeout, rate-limit), the quarter would otherwise vanish from the page. A stable :last copy of each recent quarter is refreshed on every successful fetch and served when a refetch fails, so the newest quarter never blinks in and out between visits. Source: cache.put/peek in _institutional_activity_fmp.'],
        ['Per-quarter Put/Call & shares summary (Historical Put/Call chart + Overview tiles)',
         'Closed quarters 90 days; newest 2 quarters 12 hours', 'No',
         'A small symbol-positions-summary fetch per quarter, cached under instsum:{ticker}:{quarter} keys (closed quarters frozen 90d; the 2 newest on a 12h timer via a :recent suffix). Supplies totalPuts/totalCalls per quarter for the Historical Put/Call chart, plus the Overview Total Shares Held and Put/Call Ratio tiles (read from the newest non-empty quarter). The Total Institutional Shares Held bar chart adds NO fetch — it is summed in the browser from the already-cached holder rows.'],
    ],
    [1.9, 1.35, 1.05, 2.2])
body('A full 20-quarter “cold load” happens only the first time a ticker is ever viewed '
     '(or if Redis loses the keys). After that, new quarters cost a single incremental fetch.',
     italic=True)

# ============================================================ CHART PAGE
doc.add_heading('8. Six-Month Price Chart Page', level=1)
body('Opened from “News On Chart”. Draws earnings markers and an EPS tooltip on the chart.')
add_table(
    ['Feature', 'Cached for', 'Probe', 'How it updates'],
    [
        ['Earnings History (markers + actual/estimated EPS)', 'End of Eastern day', 'No',
         'Reset daily; a newly reported quarter appears within a day. The chart and the news summary share this one cached fetch. Source: _earnings_history_data.'],
    ],
    [2.2, 1.2, 0.8, 2.3])

# ============================================================ OTHER AI
doc.add_heading('9. Other AI (Claude) Features', level=1)
add_table(
    ['Feature', 'Cached for', 'Probe', 'How it updates'],
    [
        ['Upcoming Events (catalysts in the next 90 days)', 'End of Eastern day', 'No',
         'Paid Claude call cached per ticker; reset daily, since events genuinely change day to day.'],
        ['AI Market Brief (home page)', '2 minutes', 'No',
         'See the Home Page section — listed here for completeness as the fourth Claude-backed cache (mkt:ai-summary).'],
        ['News Summary (“Analyze Period” on the chart)', 'Not cached', '—',
         'The summary depends on the user-selected date range, so it is not identical across users and is intentionally left live.'],
    ],
    [2.2, 1.2, 0.8, 2.3])

# ============================================================ SEARCH + FUND/INSTITUTION PAGES
doc.add_heading('10. Universal Search, ETF / Mutual Fund, Institution & Sector Pages', level=1)
body('The search bar matches stocks, ETFs, mutual funds, 13F institutions, and the 11 GICS '
     'sectors, and each of the non-stock asset types has its own research page. Their caching:')
add_table(
    ['Feature', 'Cached for', 'Probe', 'How it updates'],
    [
        ['Search results (per keystroke)', 'Not cached', '—',
         'Each query hits FMP symbol + name search live (deduplicated within 5 seconds by the burst cache), then one batch-quote call drops suggestions with no usable price so every clicked result loads. Sectors are matched in-process against the fixed GICS list + aliases (no FMP call). Only the two classification indexes below are cached.'],
        ['ETF symbol list (classifies search results as “ETF”)', '3 days', 'No',
         'One ~14k-row /etf-list fetch shared by every search. Also memoized in-process for a day so a no-Redis setup doesn’t refetch it per keystroke. Source: _etf_symbol_set.'],
        ['Institution name index (the search bar’s “Institutions” group)', '3 days', 'No',
         'Built from up to 20 pages of the 13F latest-filings feed (one quarter ≈ every active manager), deduplicated by CIK. Only 13F-HR (holdings report) filers are indexed — 13F-NT “notice” filers report their holdings under a parent entity and would always load empty. FMP has no institution name search, so this index IS the search. Same in-process daily memo as the ETF list. Source: _institution_index.'],
        ['Institution “loadable” verdict (per CIK)', '3 days', 'No',
         'A tiny /dates probe run on each institution hit before it is suggested: ~1% of 13F-HR filers have no processed data on any FMP endpoint (e.g. operating companies filing for treasury holdings), and this hides them so every suggested institution actually loads. A failed probe is not cached and the filer is kept (fail open). Source: _institution_has_data (instok:{cik}).'],
        ['ETF / Mutual Fund page overview (info, expense ratio, AUM, sectors, top holdings, countries)', 'End of Eastern day', 'No',
         'One bundle per symbol (fundinfo:{symbol}) from /etf/info + /etf/holdings + country weightings; funds without /etf coverage fall back to their latest N-PORT disclosure. Holdings/AUM update daily at most. Quote, chart, and news on these pages stay live.'],
        ['Institution page (portfolio, performance, industry breakdown, AUM history)', '12 hours', 'Yes — filing-dates probe',
         'Cached per (CIK, latest 13F quarter) under instpage:{cik}:{quarter}. A tiny /dates probe resolves the newest quarter, so a new quarterly filing rolls the key immediately; the 12-hour timer catches amendments within the quarter. The build diffs the latest portfolio against the prior quarter for per-position share changes.'],
        ['Sector page (today’s performance + rank, P/E + rank, ~5-year trend, largest companies, best/worst movers, industry breakdown)', '10 minutes', 'No',
         'One bundle per sector (sector:{name}) composed from four feeds: the all-sector performance snapshot (shared with the home page’s mkt:sectors) for today’s move + rank; the sector’s SPDR ETF price (XLK, XLF, …) over ~5 years for the cap-weighted cumulative-return trend — the frontend slices this one series into 1M / 3M / 6M / 1Y / 5Y views (rebasing each to 0% at its start), so range toggles need no refetch (the equal-weighted /historical-sector-performance feed badly understates the index over multi-year spans, so the ETF price is used instead); and one /company-screener call (US listings ≥ $2B cap) whose 60 largest names are quoted in a single batch-quote for today’s move → largest companies, top gainers/losers, and the industry breakdown. Market-wide, so identical for every user; a flat 10-minute timer (no probe).'],
        ['Sector P/E snapshot (the valuation tile + rank on the sector page)', '2 minutes', 'No',
         'Per-sector trailing P/E for the most recent trading day, averaged across exchanges (mkt:sector-pe). Same date-walk + shape as the home page’s sector-performance snapshot; shared by every sector page.'],
    ],
    [1.9, 0.95, 1.05, 2.6])

# ============================================================ PROBES
doc.add_heading('11. The Probes', level=1)
body('A probe is a tiny one-row FMP call whose only job is to reveal whether new data exists, '
     'so the relevant cache key can roll. Probes are deduplicated within 5 seconds per worker '
     'by the in-process burst cache, and are NOT themselves stored in Redis.')
add_table(
    ['Probe', 'FMP call (limit 1)', 'Detects', 'Feeds', 'Runs'],
    [
        ['Period probe', '/income-statement', 'a newly filed quarter/year',
         'Fundamentals statements + YoY growth', 'Once per Fundamentals load'],
        ['Grade probe', '/grades', 'a new analyst grade',
         'Recent Grades, Rating History, Consensus; main-page Analyst Consensus',
         'Once per Analyst Activity load and per main-page load'],
        ['Price-target probe', '/price-target-news', 'a new price target',
         'Recent Price Targets, Price Target Summary, Consensus, price-target tiles; main-page Price Target',
         'Once per Analyst Activity load and per main-page load'],
        ['Filing-state probe', '/.../symbol-positions-summary', 'a new/amended 13F filing in a recent quarter',
         'Newest 2 quarters of the View Activity history', 'Once per View Activity load, per newest quarter (×2)'],
        ['Filing-dates probe', '/institutional-ownership/dates', 'a new 13F quarter for a manager (by CIK)',
         'Institution page cache key (instpage:{cik}:{quarter})', 'Once per Institution page load'],
    ],
    [1.1, 1.3, 1.2, 1.95, 0.95])

# ============================================================ TTL REFERENCE
doc.add_heading('12. TTL & Constants Reference', level=1)
add_table(
    ['Constant', 'Value', 'Used by'],
    [
        ['seconds_until_eod_eastern()', 'Until next midnight US/Eastern',
         'Insider activity, Key Executives, Splits, Dividends, Company Description, Upcoming Events, Earnings History, next-earnings lookup, ETF/Mutual-Fund page overview, home-page earnings + economic calendar bundle, home-page mover universe'],
        ['_MKT_LIVE_TTL', '2 minutes',
         'Home-page index strip, sector performance, and top movers (the mover universe they rank is cached separately, end of Eastern day); the sector page’s P/E snapshot (mkt:sector-pe)'],
        ['_SECTOR_TTL', '10 minutes', 'Sector page bundle (sector:{name})'],
        ['_MKT_NEWS_TTL', '2 minutes', 'Home-page market headlines'],
        ['_MARKET_SUMMARY_TTL', '2 minutes', 'Home-page AI market brief'],
        ['_INST_RECENT_TTL', '12 hours',
         'Main-page Institutional Activity; View Activity newest-quarter holder fallback and newest-quarter Put/Call summary; Institution page bundle'],
        ['_ETF_SET_TTL / _INST_INDEX_TTL', '3 days',
         'ETF symbol list and institution name index behind the universal search bar'],
        ['_INST_IMMUTABLE_TTL', '90 days',
         'View Activity closed quarters (holders + Put/Call summary) and the newest-quarter frozen state'],
        ['_FUNDAMENTALS_TTL', '180 days', 'Fundamentals statements + YoY growth'],
        ['_ANALYST_TTL', '180 days',
         'All Analyst Activity sections; main-page Consensus & Price Target'],
        ['_TRANSCRIPT_TTL', '180 days', 'Earnings transcript summary'],
    ],
    [2.1, 1.7, 2.7])

# ============================================================ CROSS-CUTTING
doc.add_heading('13. Cross-Cutting Behavior', level=1)
bullet('Shared store: the Redis-backed cache.py layer is shared across all gunicorn worker '
       'processes (and hosts), so one fetch serves every worker and every user.')
bullet('Graceful fallback: if Redis is unset or unreachable, every cache becomes a direct '
       'fetch. The app behaves exactly as it did before caching — the cache can never break '
       'a request, only speed it up.')
bullet('Single-flight: when many requests hit the same cold key at once, one does the fetch '
       'and the rest wait for its result — preventing a “thundering herd” of duplicate calls.')
bullet('Failures are never cached: a producer returning None (timeout, error, no data) is not '
       'stored, so it is retried on the next load. A genuinely empty result (an empty list) is '
       'cached normally.')
bullet('In-process burst cache (_FMP_CACHE): a separate, per-worker, 5-second cache on every '
       'FMP call. It de-duplicates the burst of parallel calls a single page load fires and the '
       'repeated probes within a 5-second window. This is in-memory, not Redis.')
bullet('FMP rate-limit gate: a shared per-minute counter in Redis keeps the whole app under '
       'the FMP quota (a ~2,700/min budget).')
bullet('Recommended Redis config: set a memory cap with the allkeys-lru eviction policy so '
       'Redis drops the least-recently-used (coldest) keys when full instead of erroring. All '
       'cached data is re-derivable, so eviction is harmless.')

# ============================================================ NOT CACHED
doc.add_heading('14. Not Cached (Always Live)', level=1)
body('The following are intentionally fetched fresh on every request:')
bullet('Quote (real-time price).')
bullet('Company Profile.')
bullet('Key Statistics / TTM metrics (key-metrics-ttm + ratios-ttm).')
bullet('Enterprise Values.')
bullet('News Summary (“Analyze Period”) — depends on user-selected input, so not shareable.')
bullet('Search-bar queries — each keystroke’s FMP symbol/name search (only the ETF list and '
       'institution index behind the classification are cached).')

out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   'StockScope_Caching_Reference.docx')
doc.save(out)
print('WROTE', out)
