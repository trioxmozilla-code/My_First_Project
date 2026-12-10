"""Inspection form fields: dropdown options and the CATEGORIES dictionary.

Shared by the QC workspace and the portal's Workspace Rules page. Keep every
field here: its (label, type, options) is used as the form key.
"""



# =========================================================
# DROPDOWN OPTIONS
# =========================================================

MAKE_OPTIONS = [
    "Audi", "BMW", "Chevrolet", "Daewoo", "Fiat", "Ford",
    "Hindustan Motors", "Honda", "Hyundai", "Mahindra",
    "Maruti", "Mercedes-Benz", "Mitsubishi", "Opel",
    "Premier", "Skoda", "Tata", "Toyota", "Porsche",
    "Bentley", "Nissan", "Reva", "Mahindra Renault",
    "Lamborghini", "Maybach", "ICML", "Rolls-Royce",
    "San Motors", "Volkswagen", "Volvo", "Jaguar",
    "Land Rover", "Bugatti", "Maserati", "Aston Martin",
    "Renault", "Ferrari", "Peugeot", "Force", "Mini",
    "Willy", "Bajaj", "Lexus", "Ashok Leyland",
    "Infiniti", "Datsun", "Jeep", "Hummer",
    "Mahindra Ssangyong", "Isuzu", "Cadillac", "Morris",
    "Studebaker", "Chrysler", "Mazda", "DC", "Austin",
    "Caterham", "Conquest", "Dodge", "Koenigsegg",
    "Sipani", "Smart", "Subaru", "Tesla", "Kia", "MG",
    "Citroen", "Haval", "ORA", "Haima", "Strom Motors",
    "Mean Metal", "BYD", "Fisker", "OLA Electric",
    "Mclaren", "Mahindra XEV", "Mahindra BE", "Lotus",
    "PMV", "Pravaig", "Vayve Mobility", "VinFast",
    "Xiaomi", "Leapmotor", "Genesis", "JSW", "Blinq",
    "GMC", "Denza", "Other"
]

QUALITY = [
    "Select", "Good", "Average", "Bad", "Dent",
    "Scratch", "Repainted", "Replaced",
    "Not Applicable", "Not Available"
]

GLASS = [
    "Select", "Good", "Spotted", "Scratched",
    "Cracked", "Broken", "Replaced"
]

LIGHT = [
    "Select", "Ok", "Foggy", "Broken", "Cracked",
    "Scratched", "Not Applicable", "Not Available"
]

GLASS_SIDE = [
    "Select", "Good", "Scratched", "Broken", "Replaced"
]

TYRE = [
    "Select", "0-20%", "20-40%", "40-60%",
    "60-80%", "80+%", "Missing"
]

YES_NO = ["Select", "Yes", "No"]
AVAILABLE = ["Select", "Available", "Not Available"]

AVAILABLE_NA = [
    "Select", "Available", "Not Available", "Not Applicable"
]


# =========================================================
# CATEGORY DATA
# =========================================================

CATEGORIES = {

    "Basic Vehicle Detail": [
        ("Reg. No", "text", None),
        ("Make", "select", MAKE_OPTIONS),
        ("Manufacturing Date", "date", None),
        ("Model", "text", None),
        ("Version", "text", None),
        ("Registration Date", "date", None),
        ("RTO", "text", None),
        ("No of Owners", "select", [
            "Select", "First", "Second", "Third", "Fourth",
            "Fifth", "Sixth", "Seventh", "Eighth",
            "Eighth+", "Unregistered"
        ]),
        ("Color (Other)", "select", ["Select", "Other"]),
        ("Alternate Base Color (Yellow)", "select", [
            "Select", "Black", "Blue", "Bright Green",
            "Red", "Green", "Grey", "Orange", "Silver",
            "White", "Yellow", "Golden", "Brown",
            "Purple", "Pink", "Beige", "Tan",
            "Maroon", "Irish Cream"
        ]),
        ("Other Color", "text", None),
        ("Fuel Type", "select", [
            "Select", "Petrol", "Diesel", "CNG",
            "LPG", "Electric", "Hybrid", "Other"
        ]),
        ("Odometer Reading", "number", None),
        ("Seating Capacity", "number", None),
        ("Transmission", "select", [
            "Select", "Manual", "Automatic",
            "AMT", "CVT", "DCT", "Other"
        ]),
        ("Displacement", "text", None)
    ],

    "Documentation": [
        ("Chassis Number", "text", None),
        ("Engine Number", "text", None),
        ("Immobilizer", "select", [
            "Select", "Available", "Not Available", "Not Applicable"
        ]),
        ("RC Available", "select", [
            "Select", "Original", "Duplicate (Issued by RTO)",
            "Photocopy", "RC Particular", "Online", "Not Available"
        ]),
        ("Is the car under Hypothecation", "select", YES_NO),
        ("Road tax paid", "select", YES_NO),
        ("Road tax validity", "select", [
            "Select", "OTTL", "LTT", "LIMITED"
        ]),
        ("Type of Insurance", "select", [
            "Select", "Comprehensive", "Zero Dep",
            "Third Party", "Expired", "Not Available"
        ]),
        ("CNG LPG Category", "select", [
            "Select", "CNG", "LPG", "None"
        ]),
        ("CNG LPG Fitment", "select", [
            "Select", "Company Fitment", "Outside Fitment",
            "Not Applicable"
        ]),
        ("CNG LPG Fitment Endorsement RC", "select", [
            "Select", "Endorsed In RC",
            "Not Endorsed In RC", "Not Applicable"
        ]),
        ("CNG LPG Removal", "select", [
            "Select", "Removed In Vehicle",
            "Removed In Vehicle And RC", "Not Applicable"
        ]),
        ("CNG Fitness plate", "select", [
            "Select", "Valid", "Not Valid", "Not Available"
        ]),
        ("Key Available", "select", YES_NO)
    ],

    "Exterior- Front": [
        ("Bonnet Quality", "select", QUALITY),
        ("Front Bumper", "select", QUALITY),
        ("Head Light Left", "select", LIGHT),
        ("Front Panel (Crossmember)", "select", QUALITY),
        ("Head Light Right", "select", LIGHT),
        ("Front Windscreen", "select", GLASS),
        ("Fog Light Left", "select", [
            "Select", "Ok", "Broken", "Foggy", "Not Available"
        ]),
        ("Fog Light Right", "select", [
            "Select", "Ok", "Broken", "Foggy", "Not Available"
        ]),
        ("Roof Quality", "select", QUALITY),
        ("Sun roof", "select", [
            "Select", "Available", "Not Available", "Not Applicable"
        ])
    ],

    "Exterior- Right": [
        ("Front Door Right", "select", QUALITY),
        ("Rear Door Right", "select", QUALITY),
        ("Fender Right", "select", QUALITY),
        ("C Pillar Right", "select", QUALITY),
        ("Front door glass Right", "select", GLASS_SIDE),
        ("B Pillar Right", "select", QUALITY),
        ("Rear door glass Right", "select", GLASS_SIDE),
        ("A Pillar Right", "select", QUALITY),
        ("Running Board Right", "select", QUALITY),
        ("Quarter panel glass Right", "select", [
            "Select", "Good", "Scratched", "Broken",
            "Replaced", "Not Applicable"
        ]),
        ("Quarter Panel Right", "select", QUALITY),
        ("ORVM Right Availability", "select", [
            "Select", "Available", "Not Available"
        ]),
        ("Front right tyre tread", "select", TYRE),
        ("Rear right tyre tread", "select", TYRE)
    ],

    "Exterior- Back": [
        ("Rear Bumper", "select", QUALITY),
        ("Rear Windscreen", "select", GLASS),
        ("Dickey Door", "select", QUALITY),
        ("Dickey Floor", "select", QUALITY),
        ("Tail Light Right", "select", [
            "Select", "Ok", "Broken", "Cracked"
        ]),
        ("Tail Light Left", "select", [
            "Select", "Ok", "Broken", "Cracked"
        ]),
        ("Spare tyre", "select", AVAILABLE)
    ],

    "Exterior- Left": [
        ("A Pillar Left", "select", QUALITY),
        ("B Pillar Left", "select", QUALITY),
        ("Rear Door Left", "select", QUALITY),
        ("C Pillar Left", "select", QUALITY),
        ("Front Door Left", "select", QUALITY),
        ("Fender Left", "select", QUALITY),
        ("Running Board Left", "select", QUALITY),
        ("Quarter Panel Left", "select", QUALITY),
        ("Quarter panel glass Left", "select", [
            "Select", "Good", "Scratched",
            "Broken", "Replaced", "Not Applicable"
        ]),
        ("Running Board Robotic Punches Original", "select", YES_NO),
        ("Rear door glass Left", "select", GLASS_SIDE),
        ("Front door glass Left", "select", GLASS_SIDE),
        ("Quarter Panel Robotic Punches Original", "select", YES_NO),
        ("ORVM Left Availability", "select", [
            "Select", "Available", "Not Available"
        ]),
        ("Rear left tyre tread", "select", TYRE),
        ("Front left tyre tread", "select", TYRE),
        ("No. of Alloy wheels", "select", [
            "Select", "4", "5", "Not Available"
        ])
    ],

    "Exterior- Other": [
        ("Chassis Frame", "select", QUALITY),
        ("Apron Right", "select", QUALITY),
        ("Apron Left", "select", QUALITY),
        ("Number Plate", "select", AVAILABLE),
        ("Battery Performance", "select", [
            "Select", "Satisfactory", "Weak", "Not Available"
        ])
    ],

    "Interior AC": [
        ("Air condition", "select", AVAILABLE)
    ],

    "Interiors Non-Electricals": [
        ("ABS", "select", AVAILABLE),
        ("Music system", "select", AVAILABLE)
    ],

    "Road Test": [
        ("EV Charger", "select", AVAILABLE_NA),
        ("EV Battery", "select", AVAILABLE_NA),
        ("Engine/Motor Availibility", "select", [
            "Select", "Available", "Not Available",
            "Dismantle", "Not Working", "Not Applicable"
        ])
    ],

    "Recommendation": [
        ("Proposer Name", "text", None),
        ("Other Details", "textarea", None),
        ("Yard Location/Inspection Site", "text", None),
        ("Customer Name", "text", None),
        ("Client Name", "text", None),
        ("Loan No/Ref No", "text", None),
        ("Comments", "textarea", None),
        ("Overall Condition", "radio", ["Good", "Average"]),
        ("Accidental/Structural damage", "checkbox", None)
    ]
}


# Photo tagging options (part names shown in the Image Manager)
VEHICLE_PARTS = [
    "Select Part",
    "Profile Photo",
    "Front",
    "Rear",
    "Left",
    "Right",
    "Front Left",
    "Front Right",
    "Rear Left",
    "Rear Right",
    "Doors",
    "Boot",
    "Interior",
    "360",
    "Front View",
    "Front Bumper",
    "Bonnet",
    "Front Windshield",
    "Head Light Left",
    "Head Light Right",
    "Fog Light Left",
    "Fog Light Right",
    "Front Panel",
    "Roof",
    "Sunroof",
    "Fender Left",
    "Fender Right",
    "Front Door Left",
    "Front Door Right",
    "Rear Door Left",
    "Rear Door Right",
    "A Pillar Left",
    "A Pillar Right",
    "B Pillar Left",
    "B Pillar Right",
    "C Pillar Left",
    "C Pillar Right",
    "Quarter Panel Left",
    "Quarter Panel Right",
    "ORVM Left",
    "ORVM Right",
    "Rear View",
    "Rear Bumper",
    "Boot / Dickey",
    "Rear Windshield",
    "Tail Light Left",
    "Tail Light Right",
    "Dashboard",
    "Steering",
    "Front Seats",
    "Rear Seats",
    "Interior Roof",
    "Door Trims",
    "Music System",
    "AC Controls",
    "Odometer",
    "Engine",
    "Battery",
    "Front Left Tyre",
    "Front Right Tyre",
    "Rear Left Tyre",
    "Rear Right Tyre",
    "Spare Tyre",
    "Interior Other",
    "Exterior Other",
    "Other"
]


# Document types (Documents tab of the Image Manager)
DOCUMENT_TYPES = [
    "Select Type",
    "Chassis Number",
    "Engine Number",
    "VIN Plate",
    "Inventory Yard Copy",
    "RC",
    "Insurance",
    "Other"
]

# One tagging system for photos AND documents:
#  - a photo given one of these tags moves to the Documents tab
#  - an image document given one of the PHOTO_ONLY_TAGS moves to the Photos tab
DOCUMENT_TAGS = [t for t in DOCUMENT_TYPES if t not in ("Select Type", "Other")]
PHOTO_ONLY_TAGS = [t for t in VEHICLE_PARTS if t not in ("Select Part", "Other")]

# older saved photos used the tag "Chassis"
LEGACY_TAGS = {"Chassis": "Chassis Number"}