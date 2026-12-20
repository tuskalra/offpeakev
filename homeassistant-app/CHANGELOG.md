## 0.2.1
- A calendar trip such as `offpeakev: 80%` was not charged when the parked car sent no new battery % after it was plugged in.
  Now the last reading counts until the car reports again.
- A power sensor that froze could hide a car that had stopped charging.
- The app waits up to five minutes for entities that come back late after a power cut.
- Old calendar events no longer give warnings, and Outlook time zone names are read correctly.

## 0.2.0
First version as a Home Assistant app.
