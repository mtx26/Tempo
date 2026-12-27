# Use Tempo

Talk to Lia, the home's assistant in Home Assistant (its own agent in Assist), or to Claude, and
speak naturally. Tempo's instructions ask for answers in French. The requests below are
examples, with English translations. The rules they rely on are in
[How Tempo works](how-it-works.md#core-rules). To add, move or delete an event without an
assistant, use [Home Assistant's calendar](home-assistant-reference.md#editing-the-calendars-by-hand).

## Plan study and tasks

- « Prévois 15 heures de physique avant vendredi » (*plan 15 hours of physics before Friday*).
- « J'ai fait 45 minutes de physique » (*I did 45 minutes of physics*), then « En fait c'était
  30 » (*actually it was 30*); « Session terminée » (*session finished*).
- « Mets une séance de physique jeudi de 9 h à 11 h à la bibliothèque, pour les annales » (*put a
  physics session on Thursday from 9 to 11 at the library, for past papers*): the session is held
  at that time, with its own title, place and notes. Its two hours come out of the 15; Tempo
  places the rest around it. Missed or removed, they go back to the work left.
- « Regroupe mes séances de physique en une seule tâche » (*group my physics sessions into one
  task*): the sessions already held at a time keep it, their place and their notes.
- « J'ai fini mon rapport » (*I finished my report*): the remaining sessions are removed.

## Add events

- « Dentiste jeudi à 14 h au centre-ville » (*dentist on Thursday at 2 pm in the city centre*).
- « Cinéma samedi soir, 2 h 30, quand ça m'arrange » (*cinema on Saturday evening, two and a
  half hours, whenever it suits me*).
- « Solfège tous les mardis à 19 h jusqu'à fin janvier » (*music theory every Tuesday at 7 pm
  until the end of January*), then « Annule celui de la semaine prochaine » (*cancel next
  week's*) or « À partir de février, c'est à 20 h » (*from February, it's at 8 pm*).

## Set availability and preferences

- « Je ne suis pas disponible samedi matin » (*I'm not available on Saturday morning*): all
  activities.
- « Pas d'entraînement jeudi » (*no training on Thursday*): that category only.
- « Cette semaine, plutôt le soir pour le sport » (*this week, preferably evenings for sport*):
  a temporary preference that expires on its own.

## Give an item a time

- An activity is fixed or flexible; there is no lock.
- « Mets la marche jeudi à 15 h » (*put the walk on Thursday at 3 pm*) places the activity at
  that time and holds it there with a strict condition, even a time already past or
  « maintenant » (*now*): its window widens to that time if needed. A new time replaces the
  previous one; removing the condition (or the time) frees it, and a time over no longer holds
  it: what remains is planned again. Its other conditions still apply: if they rule that time
  out, the activity stays without a slot and this is reported. The same goes for
  study or a task in one block, for the work it still needs, as long as it ends before its
  deadline, and for each occurrence of a flexible series. Work split in sessions keeps its
  time open: give it a session at that time, or a condition.
- Started items never move. A conflict between them and fixed commitments is notified, and
  nothing moves.
- « Réorganise toute ma semaine » (*reorganise my whole week*) asks for a global
  reorganisation.

## Set your residences

- « J'alterne entre chez maman et chez papa chaque vendredi : ce vendredi je vais chez papa
  après les cours » (*I alternate between Mum's and Dad's every Friday: this Friday I go to
  Dad's after classes*). The switch happens after the last class of the day, at noon on a day
  without classes.
- « Vendredi, je change de résidence à 15 h » (*Friday I switch residence at 3 pm*): that day
  only, classes or not.
- « Chez papa un week-end sur deux » (*Dad's one weekend in two*): an unequal rhythm.
- « Cette semaine je reste chez maman » (*this week I stay at Mum's*): an exception.
- « Où je dors la semaine prochaine ? » (*where do I sleep next week?*).

## Stay somewhere else

To sleep elsewhere, or to stay somewhere for a while, state the place and the period: Tempo
records a planned place from the start to the end you give, and asks for an end you did not
give.

- « Demain je dors chez papa » (*tomorrow I sleep at Dad's*).
- « On m'y conduit » (*I'm driven there*): no trip there; you are there from its start.
- « Je rentre avec ma mère » (*my mother takes me home*): no trip back; you are home from its
  end.
- A trip with nothing to do there (« l'aller en bus, le retour en voiture », *there by bus, back
  by car*) is a planned place too.

## Name places

Give a place by its name or an alias. If Tempo does not know it, it asks where it is, has you
confirm the address found and saves it under that name.

- « Ajoute le lieu Chez papa : rue de l'Exemple 12, 7000 Mons » (*add the place "Chez papa":
  rue de l'Exemple 12, 7000 Mons*). The local geocoder looks the address up, and you confirm
  it.

The synchronisation translates a class location the same way, each room by its building: the
part before the first dot (« B12.204 »: alias « B12 »). Tempo asks once for an unknown building.
Once you add the alias, the class is placed the next time Home Assistant sends its calendar:
when the calendar changes, the next day at the latest
([course calendars](home-assistant.md#options)).

## Choose how you travel

- « Comment j'arrive au campus pour 8 h ? » (*how do I get to campus by 8 am?*).
- For an activity, classes included:
  - « Je rentre par mes propres moyens » (*I'll get home on my own*): no return trip is booked,
    and you are home afterwards.
  - « J'y vais par mes propres moyens » (*I'll get there on my own*): no trip there.
  - « Je pars de chez Léa » (*I'm leaving from Léa's*): the trip starts there.
- « Depuis chez maman, on me dépose à l'arrêt de bus du village en 10 minutes » (*from Mum's,
  someone drops me at the village bus stop in 10 minutes*): a transport access point.
- « Ne me propose pas de trajet de plus de 2 h 30 » (*don't suggest trips longer than two
  and a half hours*).
- « Privilégie toujours le bus 25 de 7 h 14 » (*always prefer the 7:14 bus 25*), « Jamais le bus
  12 pour aller à l'entraînement » (*never bus 12 to go to training*) or « Cette semaine, plutôt
  le train » (*this week, preferably the train*). You can also ask for your preferences or
  delete one.

A soft preference stays recorded if another departure is needed. A strict preference that makes
a class unreachable is reported by name.

## Set reminders

- « Rappelle-moi 30 min avant le médecin » (*remind me 30 min before the doctor*).
- « Préviens-moi 30 minutes avant chaque départ » (*warn me 30 minutes before each departure*:
  the trip's notification opens then).

## Ask about the plan

- « Qu'est-ce qui a changé cette nuit ? » (*what changed overnight?*).
- « Pourquoi la chimie n'est pas planifiée ? » (*why isn't chemistry planned?*).

## Decide on a proposal

A coach's new version of a session you protected waits as a proposal. Pending proposals appear
in the "Pending approvals" sensor ([entities](home-assistant-reference.md#entities)).

- « Accepte la proposition » (*accept the proposal*).

## Confirm a change

Nothing is applied in the reply that prepares a change: Tempo shows a preview and asks for your
approval.

1. Ask for the change, or simulate a compound request: « Simule l'annulation de mon rendez-vous
   de sport et le déplacement de ma séance de physique » (*simulate cancelling my sports
   appointment and moving my physics session*). Tempo records the batch after the simulation.
2. Answer simply (« oui, vas-y », « non merci ») within 15 minutes, in the same conversation.
   When you talk to Lia from a notification, her reply has « oui » and « non » buttons.
3. Your yes publishes the plan of the preview as it is, without computing it again.

One request waits per conversation:

- A new request in the same conversation is added to the pending one. The preview shows
  everything that changes, and your answer applies to all of it.
- If the new request cannot be added (or the reply is cut short), Tempo says why, and the
  pending preview stays as it was.
- To correct a pending preview, say what changes, for example the times of an event that blocks
  a whole day. Tempo edits the prepared steps and computes a new preview.
- You can confirm and ask for something else in the same sentence (« oui, et ajoute le dentiste
  demain », *yes, and add the dentist tomorrow*). The confirmation applies to the pending
  request, and the new request gets its own preview.
- A refusal ends the message: nothing else is prepared, and Tempo asks you to say the other
  request again.

Ask for a new preview if, before your yes, the plan or one of its inputs has changed, a session
of the preview has begun, a session under way at the preview has ended without being reported
(a request that reports it itself, such as « J'ai fini », stays valid, unless the session was
marked missed meanwhile), or one of its journeys has left. A delay or another bus meanwhile does
not matter: journeys follow real time as usual.

With Claude, the same applies: Claude shows the preview and confirms it only after your answer.
Claude decides only the requests prepared with Claude, never Lia's.

A yes or a no counts only as the first thing Lia or Claude does with your message, before
reading anything: a text read after your message (an agenda title, a coach's e-mail) never
decides for you. What the assistant already has with your message, such as the title of a
coach's proposal waiting for your answer, is not covered. If Claude reads something after
showing a preview, the preview lapses and Claude shows it again before you answer.

## Undo a change

- « Qu'est-ce qui a changé dans mon planning ? » (*what changed in my plan?*): the changes, newest
  first, made by Lia, Claude, a service or by hand in Home Assistant.
- « Annule ma dernière modification » (*undo my last change*), « annule l'ajout du dentiste »
  (*undo the dentist I added*): a preview, then your approval, as for any change.
- Without an assistant: *History* on [the Tempo page](home-assistant-reference.md#the-tempo-page).

What the change wrote comes back as it was; the plan is then computed again, so a session Tempo
places may get another time. A request with several changes is undone as a whole. If the same
activity was changed again since, undo that later change first: Tempo names it. An undone change
cannot be redone: ask for it again.

Places, residences, settings and imported calendars are shown but not undone, and neither are the
changes made before version 0.43.0.

## Tempo's questions and problems

Tempo hands its questions (« Analyse est-il un examen ? », « Tu vas au cours ? », an unknown
place, a conflict) and the problems of the plan (« Aucun trajet de retour ») to Lia first.
Lia answers alone when what she reads proves the answer, and her notification shows the proof
with a button to correct it. Otherwise she sends you the question, with its answers as
buttons and « Répondre » to tell her more. A button is applied at once
([details](home-assistant-reference.md#questions-through-lia)). When your bus left without
you, the trip's notification asks « Tu vas au cours ? » itself, with its two answers as
buttons (no « Répondre »), and then shows what your press did
([details](home-assistant-reference.md#live-trip-notification)).

## Answer a clarification

If Tempo asks a question, answer it in the same conversation.

- The prepared operations and their constraints stay as a draft for 24 hours after the last
  clarification.
- Once the answers are in, the preview groups all the steps.
- Another request in the meantime is added to the draft, which keeps its question: the preview
  of everything follows your answer.
- To abandon the draft, just say so.
