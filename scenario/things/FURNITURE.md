# Furniture Catalog

## Furniture

Furniture profiles provide common dimensions, weight, and affordances. Place
instances use `furniture:<id>` in the `Thing` column of the `GEOMETRY.md` Items table.
Each instance has a unique ID and a location in its place. A local Contents entry
can add descriptions or interactions. Anchored furniture stays in place.
Lifting loose furniture requires carrying capacity. A `weapon:<id>` reference
uses the corresponding profile from `WEAPONS.md`.

| id | name | size_ft | weight_lb | anchored | affordances | weapon |
|---|---|---:|---:|---|---|---|
| bar_stool | Bar stool | 3 | 8 | no | sittable | improvised_stool |
| stool | Stool | 2 | 8 | no | sittable | improvised_stool |
| chair | Chair | 3 | 15 | no | sittable | - |
| barber_chair | Barber chair | 4 | 110 | yes | sittable | - |
| bench | Bench | 5 | 45 | no | sittable | - |
| booth | Booth | 5 | 80 | yes | sittable | - |
| pew | Pew | 8 | 100 | yes | sittable | - |
| bed | Bed | 7 | 85 | no | sittable | - |
| table | Table | 5 | 60 | no | sittable | - |
| cot | Cot | 6 | 30 | no | sittable | - |
