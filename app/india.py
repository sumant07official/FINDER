"""India states & union territories (36). Districts, cities and localities are
loaded live from OpenStreetMap and cached, so they stay current."""

# name, ISO 3166-2 code, approximate centre (lat, lon) used only to centre the map.
STATES: list[dict] = [
    {"name": n, "iso": iso, "lat": lat, "lon": lon}
    for n, iso, lat, lon in [
        ("Andaman and Nicobar Islands", "IN-AN", 11.67, 92.74),
        ("Andhra Pradesh", "IN-AP", 15.91, 79.74),
        ("Arunachal Pradesh", "IN-AR", 28.22, 94.73),
        ("Assam", "IN-AS", 26.20, 92.94),
        ("Bihar", "IN-BR", 25.10, 85.31),
        ("Chandigarh", "IN-CH", 30.73, 76.78),
        ("Chhattisgarh", "IN-CT", 21.28, 81.87),
        ("Dadra and Nagar Haveli and Daman and Diu", "IN-DH", 20.40, 72.83),
        ("Delhi", "IN-DL", 28.61, 77.21),
        ("Goa", "IN-GA", 15.30, 74.12),
        ("Gujarat", "IN-GJ", 22.26, 71.19),
        ("Haryana", "IN-HR", 29.06, 76.09),
        ("Himachal Pradesh", "IN-HP", 31.10, 77.17),
        ("Jammu and Kashmir", "IN-JK", 33.78, 76.58),
        ("Jharkhand", "IN-JH", 23.61, 85.28),
        ("Karnataka", "IN-KA", 15.32, 75.71),
        ("Kerala", "IN-KL", 10.85, 76.27),
        ("Ladakh", "IN-LA", 34.15, 77.58),
        ("Lakshadweep", "IN-LD", 10.57, 72.64),
        ("Madhya Pradesh", "IN-MP", 22.97, 78.66),
        ("Maharashtra", "IN-MH", 19.75, 75.71),
        ("Manipur", "IN-MN", 24.66, 93.91),
        ("Meghalaya", "IN-ML", 25.47, 91.37),
        ("Mizoram", "IN-MZ", 23.16, 92.94),
        ("Nagaland", "IN-NL", 26.16, 94.56),
        ("Odisha", "IN-OR", 20.95, 85.10),
        ("Puducherry", "IN-PY", 11.94, 79.81),
        ("Punjab", "IN-PB", 31.15, 75.34),
        ("Rajasthan", "IN-RJ", 27.02, 74.22),
        ("Sikkim", "IN-SK", 27.53, 88.51),
        ("Tamil Nadu", "IN-TN", 11.13, 78.66),
        ("Telangana", "IN-TG", 18.11, 79.02),
        ("Tripura", "IN-TR", 23.94, 91.99),
        ("Uttar Pradesh", "IN-UP", 26.85, 80.95),
        ("Uttarakhand", "IN-UT", 30.07, 79.02),
        ("West Bengal", "IN-WB", 22.99, 87.85),
    ]
]

STATE_BY_NAME = {s["name"].lower(): s for s in STATES}

RADIUS_OPTIONS_KM = [1, 2, 5, 10, 15, 25, 50]
MAX_RADIUS_KM = 100
