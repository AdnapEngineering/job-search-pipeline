"""US state names by postal abbreviation, and large US cities, for rules that read locations."""
import re

US_STATES = {
    'al': 'alabama', 'ak': 'alaska', 'az': 'arizona', 'ar': 'arkansas', 'ca': 'california', 'co': 'colorado',
    'ct': 'connecticut', 'de': 'delaware', 'fl': 'florida', 'ga': 'georgia', 'hi': 'hawaii', 'id': 'idaho',
    'il': 'illinois', 'in': 'indiana', 'ia': 'iowa', 'ks': 'kansas', 'ky': 'kentucky', 'la': 'louisiana',
    'me': 'maine', 'md': 'maryland', 'ma': 'massachusetts', 'mi': 'michigan', 'mn': 'minnesota',
    'ms': 'mississippi', 'mo': 'missouri', 'mt': 'montana', 'ne': 'nebraska', 'nv': 'nevada',
    'nh': 'new hampshire', 'nj': 'new jersey', 'nm': 'new mexico', 'ny': 'new york', 'nc': 'north carolina',
    'nd': 'north dakota', 'oh': 'ohio', 'ok': 'oklahoma', 'or': 'oregon', 'pa': 'pennsylvania',
    'ri': 'rhode island', 'sc': 'south carolina', 'sd': 'south dakota', 'tn': 'tennessee', 'tx': 'texas',
    'ut': 'utah', 'vt': 'vermont', 'va': 'virginia', 'wa': 'washington', 'wv': 'west virginia',
    'wi': 'wisconsin', 'wy': 'wyoming', 'dc': 'district of columbia',
}

# Cities postings name without a state. Ones that are also everyday or product words ("mobile", "phoenix") are left out.
US_CITIES = (
    'new york city', 'nyc', 'brooklyn', 'manhattan', 'san francisco', 'sf', 'bay area', 'silicon valley', 'los angeles',
    'san diego', 'san jose', 'oakland', 'palo alto', 'mountain view', 'menlo park', 'sunnyvale', 'santa clara',
    'santa monica', 'sacramento', 'seattle', 'bellevue', 'portland', 'denver', 'boulder', 'salt lake city', 'las vegas',
    'austin', 'dallas', 'houston', 'san antonio', 'chicago', 'detroit', 'minneapolis', 'milwaukee', 'indianapolis',
    'columbus', 'cleveland', 'cincinnati', 'pittsburgh', 'philadelphia', 'boston', 'baltimore', 'washington dc',
    'washington d.c.', 'arlington', 'atlanta', 'charlotte', 'raleigh', 'nashville', 'miami', 'orlando', 'tampa',
    'st. louis', 'st louis', 'kansas city', 'new orleans',
)

# A location that only counts places: Workday gives "2 Locations" for a role posted in several, and lists them only on the
# posting itself (scrape.py reads them from there)
_LOCATION_COUNT_RE = re.compile(r'\d+\s+locations?', re.IGNORECASE)


# What a feed puts in the location field when it has none
UNSPECIFIED_LOCATIONS = {'', 'not specified', 'unspecified', 'n/a', 'none'}


def is_location_count(loc: str | None) -> bool:
    """True for a location such as "3 Locations", which names no place."""
    return bool(_LOCATION_COUNT_RE.fullmatch((loc or '').strip()))
