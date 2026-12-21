"""Country and US state choices and normalization data."""

COUNTRY_CHOICES = [
    ("USA", "United States"),
    ("CAN", "Canada"),
    ("GBR", "United Kingdom"),
    ("AUS", "Australia"),
    ("DEU", "Germany"),
    ("FRA", "France"),
    ("NZL", "New Zealand"),
    ("CHE", "Switzerland"),
    ("AUT", "Austria"),
    ("NLD", "Netherlands"),
    ("SWE", "Sweden"),
    ("NOR", "Norway"),
    ("DNK", "Denmark"),
    ("FIN", "Finland"),
    ("ESP", "Spain"),
    ("ITA", "Italy"),
    ("POL", "Poland"),
    ("CZE", "Czech Republic"),
    ("HUN", "Hungary"),
    ("SVK", "Slovakia"),
    ("SVN", "Slovenia"),
    ("HRV", "Croatia"),
    ("ROU", "Romania"),
    ("BGR", "Bulgaria"),
    ("GRC", "Greece"),
    ("PRT", "Portugal"),
    ("BEL", "Belgium"),
    ("LUX", "Luxembourg"),
    ("IRL", "Ireland"),
    ("ARG", "Argentina"),
    ("BRA", "Brazil"),
    ("CHL", "Chile"),
    ("ZAF", "South Africa"),
    ("JPN", "Japan"),
    ("KOR", "South Korea"),
    ("SGP", "Singapore"),
    ("OTHER", "Other (please specify in comments)"),
]

# The application choices use three-letter codes while Member.country stores
# two-letter ISO codes. Include the two-letter values for legacy applications.
COUNTRY_CODE_TO_MEMBER = {
    "USA": "US",
    "US": "US",
    "CAN": "CA",
    "GBR": "GB",
    "AUS": "AU",
    "DEU": "DE",
    "FRA": "FR",
    "NZL": "NZ",
    "CHE": "CH",
    "AUT": "AT",
    "NLD": "NL",
    "SWE": "SE",
    "NOR": "NO",
    "DNK": "DK",
    "FIN": "FI",
    "ESP": "ES",
    "ITA": "IT",
    "POL": "PL",
    "CZE": "CZ",
    "HUN": "HU",
    "SVK": "SK",
    "SVN": "SI",
    "HRV": "HR",
    "ROU": "RO",
    "BGR": "BG",
    "GRC": "GR",
    "PRT": "PT",
    "BEL": "BE",
    "LUX": "LU",
    "IRL": "IE",
    "ARG": "AR",
    "BRA": "BR",
    "CHL": "CL",
    "ZAF": "ZA",
    "JPN": "JP",
    "KOR": "KR",
    "SGP": "SG",
}
COUNTRY_CODE_TO_MEMBER.update(
    {member_code: member_code for member_code in COUNTRY_CODE_TO_MEMBER.values()}
)

COUNTRY_NAME_TO_MEMBER = {
    name.upper(): COUNTRY_CODE_TO_MEMBER[code]
    for code, name in COUNTRY_CHOICES
    if code in COUNTRY_CODE_TO_MEMBER
}
# Legacy spelling used by some existing application records.
COUNTRY_NAME_TO_MEMBER["UNITED STATES OF AMERICA"] = "US"

US_STATE_CHOICES = [
    ("AL", "Alabama"),
    ("AK", "Alaska"),
    ("AZ", "Arizona"),
    ("AR", "Arkansas"),
    ("CA", "California"),
    ("CO", "Colorado"),
    ("CT", "Connecticut"),
    ("DE", "Delaware"),
    ("FL", "Florida"),
    ("GA", "Georgia"),
    ("HI", "Hawaii"),
    ("ID", "Idaho"),
    ("IL", "Illinois"),
    ("IN", "Indiana"),
    ("IA", "Iowa"),
    ("KS", "Kansas"),
    ("KY", "Kentucky"),
    ("LA", "Louisiana"),
    ("ME", "Maine"),
    ("MD", "Maryland"),
    ("MA", "Massachusetts"),
    ("MI", "Michigan"),
    ("MN", "Minnesota"),
    ("MS", "Mississippi"),
    ("MO", "Missouri"),
    ("MT", "Montana"),
    ("NE", "Nebraska"),
    ("NV", "Nevada"),
    ("NH", "New Hampshire"),
    ("NJ", "New Jersey"),
    ("NM", "New Mexico"),
    ("NY", "New York"),
    ("NC", "North Carolina"),
    ("ND", "North Dakota"),
    ("OH", "Ohio"),
    ("OK", "Oklahoma"),
    ("OR", "Oregon"),
    ("PA", "Pennsylvania"),
    ("RI", "Rhode Island"),
    ("SC", "South Carolina"),
    ("SD", "South Dakota"),
    ("TN", "Tennessee"),
    ("TX", "Texas"),
    ("UT", "Utah"),
    ("VT", "Vermont"),
    ("VA", "Virginia"),
    ("WA", "Washington"),
    ("WV", "West Virginia"),
    ("WI", "Wisconsin"),
    ("WY", "Wyoming"),
    ("DC", "District of Columbia"),
    # Military APO regions (USPS special service)
    ("AA", "APO (Armed Forces Americas)"),
    ("AE", "APO (Armed Forces Europe)"),
    ("AP", "APO (Armed Forces Pacific)"),
]

US_STATE_CODES = {code for code, _ in US_STATE_CHOICES}
US_STATE_NAME_TO_CODE = {name.casefold(): code for code, name in US_STATE_CHOICES}


def normalize_us_state(value):
    """Return the 2-letter code for a recognized state code or spelled-out name.

    Recognizes both directions ("MD" and "Maryland", any casing) and tolerates
    surrounding/duplicated whitespace. Anything unrecognized (non-US regions,
    misspellings, PR/VI/etc.) returns None so callers can fall back to their
    existing freeform handling. See issue #1227.
    """
    text = " ".join((value or "").split())  # trim + collapse inner whitespace
    if not text:
        return None
    if text.upper() in US_STATE_CODES:
        return text.upper()
    return US_STATE_NAME_TO_CODE.get(text.casefold())
