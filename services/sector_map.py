"""Sector of every F&O stock, exactly as NSE classifies it (Dec 22 2026).

Source: the "Industry" column of NSE Indices' own list (niftyindices.com, ind_nifty500list.csv /
ind_niftytotalmarket_list.csv, file dated 22 Dec 2026; the 7 stocks new to F&O on 30 Dec from the file of 30 Dec). Only these labels are shortened for display:
Auto = Automobile and Auto Components, FMCG = Fast Moving Consumer Goods, IT = Information Technology,
Oil, Gas & Fuels = Oil Gas & Consumable Fuels, Telecom = Telecommunication.
Do NOT place a stock by judgement: look it up in that file. The nightly data check warns when an F&O stock is missing here.
The frontend copy is lib/sectors.ts; keep the two in step.
"""

SECTOR_MAP = {
    'Auto': ['ATHERENERG', 'BAJAJ-AUTO', 'BHARATFORG', 'BOSCHLTD', 'EICHERMOT', 'FORCEMOT', 'HEROMOTOCO', 'HYUNDAI', 'M&M', 'MARUTI', 'MOTHERSON', 'SONACOMS', 'TIINDIA', 'TMPV', 'TVSMOTOR', 'UNOMINDA'],
    'Capital Goods': ['ABB', 'APARINDS', 'APLAPOLLO', 'ASHOKLEY', 'ASTRAL', 'BDL', 'BEL', 'BHEL', 'CGPOWER', 'COCHINSHIP', 'CUMMINSIND', 'DATAPATTNS', 'ENRIN', 'GVT&D', 'HAL', 'HBLENGINE', 'INOXWIND', 'KAYNES', 'KEI', 'MAZDOCK', 'POLYCAB', 'POWERINDIA', 'PREMIERENE', 'SIEMENS', 'SUPREMEIND', 'SUZLON', 'SYRMA', 'TDPOWERSYS', 'WAAREEENER'],
    'Chemicals': ['COROMANDEL', 'NAVINFLUOR', 'PIDILITIND', 'PIIND', 'SOLARINDS', 'SRF', 'UPL'],
    'Construction': ['LT', 'NBCC', 'RVNL'],
    'Construction Materials': ['AMBUJACEM', 'GRASIM', 'SHREECEM', 'ULTRACEMCO'],
    'Consumer Durables': ['AMBER', 'ASIANPAINT', 'BLUESTARCO', 'CROMPTON', 'DIXON', 'HAVELLS', 'KALYANKJIL', 'PGEL', 'TITAN', 'VOLTAS'],
    'Consumer Services': ['DMART', 'ETERNAL', 'INDHOTEL', 'JUBLFOOD', 'LENSKART', 'NAUKRI', 'NYKAA', 'SWIGGY', 'TRENT', 'VMM'],
    'FMCG': ['BRITANNIA', 'COLPAL', 'CUPID', 'DABUR', 'GODFRYPHLP', 'GODREJCP', 'HINDUNILVR', 'ITC', 'MARICO', 'NESTLEIND', 'PATANJALI', 'RADICO', 'TATACONSUM', 'UNITDSPR', 'VBL'],
    'Financial Services': ['360ONE', 'ABCAPITAL', 'ANANDRATHI', 'ANGELONE', 'AUBANK', 'AXISBANK', 'BAJAJFINSV', 'BAJAJHLDNG', 'BAJFINANCE', 'BANDHANBNK', 'BANKBARODA', 'BANKINDIA', 'BSE', 'CAMS', 'CANBK', 'CDSL', 'CHOLAFIN', 'CUB', 'FEDERALBNK', 'GROWW', 'HDFCAMC', 'HDFCBANK', 'HDFCLIFE', 'ICICIBANK', 'ICICIGI', 'ICICILIFE', 'IDFCFIRSTB', 'IEX', 'INDIANB', 'INDUSINDBK', 'IREDA', 'IRFC', 'JIOFIN', 'KARURVYSYA', 'KFINTECH', 'KOTAKBANK', 'LICHSGFIN', 'LICI', 'LTF', 'MAHABANK', 'MANAPPURAM', 'MCX', 'MFSL', 'MOTILALOFS', 'MUTHOOTFIN', 'NAM-INDIA', 'PAYTM', 'PFC', 'PNB', 'PNBHOUSING', 'POLICYBZR', 'RBLBANK', 'RECLTD', 'SBICARD', 'SBILIFE', 'SBIN', 'SHRIRAMFIN', 'UJJIVANSFB', 'UNIONBANK', 'YESBANK'],
    'Healthcare': ['ACUTAAS', 'ALKEM', 'APOLLOHOSP', 'AUROPHARMA', 'BIOCON', 'CIPLA', 'DIVISLAB', 'DRREDDY', 'FORTIS', 'GLENMARK', 'LAURUSLABS', 'LUPIN', 'MANKIND', 'MAXHEALTH', 'SUNPHARMA', 'TORNTPHARM', 'WOCKPHARMA', 'ZYDUSLIFE'],
    'IT': ['COFORGE', 'HCLTECH', 'INFY', 'KPITTECH', 'LTM', 'MPHASIS', 'OFSS', 'PERSISTENT', 'SAGILITY', 'TATAELXSI', 'TCS', 'TECHM', 'WIPRO'],
    'Metals & Mining': ['ADANIENT', 'HINDALCO', 'HINDZINC', 'JINDALSTEL', 'JSWSTEEL', 'LLOYDSME', 'NATIONALUM', 'NMDC', 'SAIL', 'TATASTEEL', 'VEDL'],
    'Oil, Gas & Fuels': ['BPCL', 'COALINDIA', 'GAIL', 'HINDPETRO', 'IOC', 'OIL', 'ONGC', 'PETRONET', 'RELIANCE'],
    'Power': ['ADANIENSOL', 'ADANIGREEN', 'ADANIPOWER', 'JSWENERGY', 'NHPC', 'NTPC', 'POWERGRID', 'TATAPOWER'],
    'Realty': ['DLF', 'GODREJPROP', 'LODHA', 'OBEROIRLTY', 'PHOENIXLTD', 'PRESTIGE'],
    'Services': ['ADANIPORTS', 'CONCOR', 'DELHIVERY', 'GMRAIRPORT', 'INDIGO'],
    'Telecom': ['BHARTIARTL', 'IDEA', 'INDUSTOWER'],
    'Textiles': ['PAGEIND'],
}

SYMBOL_SECTOR = {sym: sec for sec, syms in SECTOR_MAP.items() for sym in syms}
