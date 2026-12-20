# Spider silk in Driftmoor

A creature with Web Sense and Web Walker can spend a turn on the intent
`I spin a web east.` Substitute north, south or west to change direction.
The session resolves the attempt in Python. A controller can also call
`engine.webs.spin_web` with the same actor, condition, geometry and item store.
The controller still needs to choose the action.

The spider stands at the midpoint of the near edge. Each 5 ft square extends
2 ft above a flat floor within a single zone. Sheets that touch share vibrations.
Live sheets cannot overlap new silk. Repeating the exact placement of one's own
sheet repairs up to 1 HP. Successful construction and repair each add one
percentage point of hunger. Invalid attempts leave hunger and silk unchanged
apart from ordinary passage of time.

## Initial balance

- New sheets have 5 HP. Authored sheets retain their specified maximum.
- Each active scene day (1,440 game minutes) costs 1 HP. The world database
  stores partial days with the Thing. Inactive scenes do not advance.
- Ordinary movement removes HP equal to body width in feet times distance
  travelled in silk in feet divided by five. A 5 ft crossing costs a sheet
  0.5 HP for a cave rat and 2 HP for Gil. Unspecified width defaults to 2 ft.
  Web Walkers, high flyers and teleportation leave the silk alone.
- At zero HP a sheet stops conducting vibrations and slowing movement.
  Its Thing remains as a repairable remnant.

The offline spider simulator has its own movement and time loop. Its existing
benchmarks do not enable these mechanics or train a spinning decision.

Shadowbeasts are semi-corporeal but have no silk immunity. They trigger contact
while on connected silk. Both Driftmoor and the spider simulator read their
4 ft wide, 4 ft deep, 3 ft high body from the shadowbeast IDENTITY.md.
A full crossing removes 4 HP, so the second crossing breaks a fresh sheet.
