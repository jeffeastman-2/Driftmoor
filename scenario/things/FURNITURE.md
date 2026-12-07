# Furniture Catalog

## Furniture

Furniture profiles provide common dimensions, weight, and affordances. Place
instances use `furniture:<id>` in the `Thing` column of the `GEOMETRY.md` Items table.
Each instance has a unique ID and a location in its place. A local Contents entry
can add descriptions or interactions. Anchored furniture stays in place.
Lifting loose furniture requires carrying capacity. A `weapon:<id>` reference
uses the corresponding profile from `WEAPONS.md`. The `supports_items`
affordance allows placement and pickup at the profile's `surface_height_ft`
above the object's anchor.

| id | name | size_ft | weight_lb | anchored | affordances | weapon | surface_height_ft |
|---|---|---:|---:|---|---|---|---:|
| bar_stool | Bar stool | 3 | 8 | no | sittable, supports_items | improvised_stool | 2.5 |
| stool | Stool | 2 | 8 | no | sittable, supports_items | improvised_stool | 1.5 |
| chair | Chair | 3 | 15 | no | sittable, supports_items | - | 1.5 |
| barber_chair | Barber chair | 4 | 110 | yes | sittable | - | - |
| bench | Bench | 5 | 45 | no | sittable, supports_items | - | 1.5 |
| booth | Booth | 5 | 80 | yes | sittable, supports_items | - | 1.5 |
| pew | Pew | 8 | 100 | yes | sittable, supports_items | - | 1.5 |
| bed | Bed | 7 | 85 | no | sittable, supports_items | - | 2 |
| table | Table | 5 | 60 | no | sittable, supports_items | - | 2.5 |
| cot | Cot | 6 | 30 | no | sittable | - | - |
| bar_counter | Bar counter | 13 | 200 | yes | supports_items | - | 3.5 |
| guest_room_chest | Small wooden chest | 3 | 25 | no | container, supports_items | - | 1.5 |
