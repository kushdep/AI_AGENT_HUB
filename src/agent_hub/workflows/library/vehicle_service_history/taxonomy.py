"""Fixed classification values for vehicle service histories (the Vahan Service History report).

``config/workflows/vehicle-service-history.yaml`` repeats these lists as JSON Schema enums for the
``classify`` step; a unit test keeps the two in step. Service type, settlement (billing) type, action and the
body-panel views come from the report template. The data dictionary's own service-type values (Periodic,
Running Repair, Recall) differ from the template's; the template wins because it is what gets filled. The
component list is a starting point, refined as labelled documents arrive.
"""

from __future__ import annotations

from typing import Literal

View = Literal["front", "rear", "left", "right", "top"]

SERVICE_TYPES = ("Regular Service", "Free Service", "Major Repair", "Accident Repair", "Other")
BILLING_TYPES = ("Customer Paid", "Insurance Claim", "Free", "Warranty")
ACTIONS = ("Replaced", "Repaired", "Paint Work", "Inspected")

# Body panel -> the report view it is drawn on.
PANEL_VIEWS: dict[str, View] = {
    "Front Bumper": "front",
    "Front Grille": "front",
    "Headlamp LH": "front",
    "Headlamp RH": "front",
    "Fog Lamp LH": "front",
    "Fog Lamp RH": "front",
    "Windshield": "front",
    "Rear Bumper": "rear",
    "Tailgate / Boot Lid": "rear",
    "Tail Lamp LH": "rear",
    "Tail Lamp RH": "rear",
    "Rear Windshield": "rear",
    "Front Fender LH": "left",
    "Front Door LH": "left",
    "Rear Door LH": "left",
    "Quarter Panel LH": "left",
    "ORVM LH": "left",
    "Running Board LH": "left",
    "Front Fender RH": "right",
    "Front Door RH": "right",
    "Rear Door RH": "right",
    "Quarter Panel RH": "right",
    "ORVM RH": "right",
    "Running Board RH": "right",
    "Bonnet": "top",
    "Roof": "top",
    "Sunroof": "top",
}
PANELS = tuple(PANEL_VIEWS)

COMPONENTS = (
    "Engine Oil",
    "Oil Filter",
    "Air Filter",
    "Cabin / AC Filter",
    "Fuel Filter",
    "Spark Plugs",
    "Brake Pads",
    "Brake Shoes",
    "Brake Discs / Drums",
    "Brake Fluid",
    "Coolant",
    "Battery",
    "Tyres",
    "Wheel Alignment & Balancing",
    "Clutch",
    "Transmission / Gear Oil",
    "Suspension",
    "Steering",
    "AC System",
    "Wiper Blades",
    "Lights & Bulbs",
    "Electrical",
    "Timing Belt / Chain",
    "Drive Belt",
    "Exhaust",
    "Engine",
    "Body Panel",
    "Glass",
    "Washing & Cleaning",
    "Other",
)
