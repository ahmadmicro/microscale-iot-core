# Microscale IoT core

Sends the Home Assistant devices you choose to Microscale IoT core, so they show on your
Microscale dashboard and Microscale's energy planner can see and switch them.

## Set up

1. Get a **hub key** for your site from Microscale (it is shown once, so keep it safe).
2. Paste it into this add-on's **Hub key** setting and start the add-on.
3. In Home Assistant, open **Settings → Labels** and make a label called **Microscale**.
   Put it on each device (or single entity) you want to send. Nothing is sent without it.

Labels you add or remove later are picked up within a few seconds; no restart.

## What is sent

Temperature, humidity, pressure, light level, CO₂, power, energy, voltage, current,
water flow and volume, battery, signal strength, motion, doors and windows, leaks, and
anything that switches on and off (switches, lights, input booleans). Climate controls,
covers, fans and dimming are not sent yet. The add-on's log lists each labelled entity it
leaves out and why.

## Switching

Microscale can switch your switches and lights on and off. When **you** switch one in Home
Assistant, Microscale leaves it that way for the **Hold** time (60 minutes by default) before
its planner may change it again. A wall switch or a Home Assistant automation is not a hold.
