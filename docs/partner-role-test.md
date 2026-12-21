# Testing installer sites and handover

What this tests: an installer sets up a site for a customer in Forge, then hands it over with a
code. Your account (ahmadabubakar.02023@gmail.com) is set up as an installer.

You need:

- **Installer:** your usual Forge account. Sign in at https://forge.microscale.net.
- **Customer:** a second email you can receive mail on. Sign up for Forge with it and verify it.
  Use a private window, so both accounts can stay signed in at once.
- **Third account (optional):** for step 7, any other account that is not yours.

Write down what you see at each step: pass, or what happened instead, with a screenshot.

## 1. Find the installer page

1. As the installer, open https://forge.microscale.net/account.
2. "Installer sites →" should be listed under "Your hubs →". Open it.
3. As the customer, open /account: there should be no "Installer sites" link.
   Open https://forge.microscale.net/partner directly: it should say the page is for
   Microscale installers.

## 2. Make a site

1. On Installer sites, type a name, e.g. "Test farm, Kano", and press **Make site**.
2. It should appear under **Setting up** with a name like `pt-abcd2345` and "Not handed over yet".
3. An empty name should not be accepted.

## 3. Device keys

1. On the site, press **Show device keys**: "No device keys yet."
2. Type a device name, e.g. `pump controller`, and press **New device key**.
3. A key starting `msk_` is shown once, with a device name like `pump-controller-1a2b`. It is
   listed with "not online yet".
4. Make a second key, then **Revoke** it: it shows "revoked".

## 4. Hubs

There is a test hub in stock with no hardware behind it: **hub-95anuy**, code **9cb5-mr3t-vzn2**.
It never comes online, so it stays "waiting".

1. Check **Add hub** stays greyed out until 12 letters and digits are typed.
2. Type a wrong code (e.g. `2222-3333-4444`) and press **Add hub**: "No hub has that code".
3. Type `9cb5-mr3t-vzn2` and press **Add hub**: "hub-95anuy is on this site".
4. The hub is listed with "waiting for the hub to come online".
5. Add the same code again: "is already on this site".
6. Leave it on the site for the handover. In step 6 the customer should see it too.

At the end (after step 8), as the customer, press **Remove** on hub-95anuy and confirm: it leaves
the site, and its code works again.

## 5. Hand over

1. Press **Hand over to the customer**. A code `xxxx-xxxx-xxxx` is shown, with an end date
   14 days ahead.
2. Press **Cancel this code**, then **Hand over to the customer** again: you get a new code.
   Keep this one, and keep the cancelled one for step 4 below.
3. As the customer, open https://forge.microscale.net/account/hubs.
4. Under "Have a code from your installer?", type the cancelled code: "No handover has that code".
5. Type the new code in capitals with spaces instead of dashes, e.g. `AB2C DEF3 GH4J`, and press
   **Take over the site**. It should say "… is on your account now".

## 6. After the handover

1. As the customer, under "Set up by your installer": the site with its name, "Your installer can
   still service it", its hubs, and (under **Show device keys**) the `pump-controller` key.
2. As the installer, reload Installer sites: the site has moved to "Handed over, you still
   service" and shows the handover date. There is no handover button on it any more.
3. As the customer, type the same handover code again: it should say it is already on your account,
   or that the code has been used. It must not error.
4. As the installer, make a key on the handed-over site: this should still work.

## 7. Someone else

Sign in as the third account (or a new private window with another account) and open
https://forge.microscale.net/account/hubs. The test site must not appear. Typing the used
handover code must say it has been used.

## 8. Remove the installer

1. As the customer, press **Remove installer access** and confirm.
2. The site now says "Only you have access".
3. As the installer, reload Installer sites: the site is gone.
4. As the customer, the device keys are still listed and **Revoke** still works.

## 9. Pass it on (optional)

As the customer, press **Hand over to someone else** on the site: a code is shown. Cancel it.

## Report back

Send the list of steps with pass or what happened. Note anything that read oddly or was unclear
on the page: the wording is meant for customers and installers, not engineers.
