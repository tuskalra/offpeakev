# offpeakev

Charges your car in the cheapest hours and has it ready on time. Your charger may behave differently from the one it was
tried on, so **stay at home the first nights**, and look at the plan on the offpeakev page.

## Set it up

You need a charger that Home Assistant can already switch on and off, and a sensor that says what the charger is doing.

1. Start the app once with the settings as they are. It stops again by itself. The **Log** tab lists what looks like a
   charger in your Home Assistant.
2. On the **Configuration** tab, copy the names into *Charger switch* and *Charger status*. Choose your price area, the time
   your car should be ready, and how much energy it needs at most.
3. Under *Show unused optional configuration options*, fill in *Phone for warnings*. Otherwise a warning at night shows only
   inside Home Assistant.
4. Plug in the car and start the app. Open it with **Open web UI** to see the prices and the plan.
5. Switch on **Watchdog** on the Info tab, so that Home Assistant starts the app again if it stops working.
6. Turn off any charging timer in the car itself and in the charger's own app. Two planners get in each other's way.

The same place has more: a calendar for trips, a price limit, and your fees and tax.

## What it adds to your Home Assistant

The app makes two things when it starts, so that a crash cannot leave your car paused and empty:

- a timer called `offpeakev`
- an automation called `offpeakev watchdog`

While your car is paused, the app keeps restarting the timer. If the app dies, the timer runs out after 30 minutes and the automation
switches your charger on. The app refuses to pause anything when the automation is missing or off.

**Try it once:** with the car plugged in, stop the app and pause the charger by hand. Then open Developer tools, Actions, and run
**Timer: Start** on `timer.offpeakev` with a duration of 10 seconds. The charger must switch on when it ends.

If the charger ignores that, the automation tries again every five minutes, for six hours after the last pause. The other side of this:
in those six hours it also ends a pause that **you** set by hand. Switch the automation off if the charger has to stay off.

## Stop using it

Stop the app: it asks the charger to resume. Check that the charger is on. If you uninstall the app, then also delete the automation `offpeakev watchdog` and the
timer `offpeakev`, under Settings. Home Assistant does not do that for you.

## Questions

**It says a word is not known.** Every charger names its states differently. Add the word under *Other status words* and
say what it means. The most important one is *full*: what your charger says when the car is connected but does not want more.

**I want to charge now.** Start the charge in your charger's own app. offpeakev leaves it alone until it stops, for at most
six hours.

**My country is not Sweden, Germany or Austria.** Make a free account at [ENTSO-E](https://transparency.entsoe.eu), ask
them for an API token, and paste it under *ENTSO-E token*. This has not been tried against the live service yet, so please tell us.

**My charger has a current limit and no switch.** Use that number as *Charger switch*. Then you also have to fill in *Normal current*, never more than your charger and cable are made for.

**Where are the prices from?** They are wholesale prices, without your fees and tax unless you add them.

## What it can see

The app gets its own access to Home Assistant, and Home Assistant does not limit that access to single devices. offpeakev reads your
list of entities, the timer and the automation, and switches only the charger you chose. It sends nothing to us.
The page is only reachable through Home Assistant. The code is open: <https://github.com/tuskalra/offpeakev>

## Tell us

Works with your charger, or does not? Both help:
[charger report](https://github.com/tuskalra/offpeakev/issues/new?template=charger_report.yml).
