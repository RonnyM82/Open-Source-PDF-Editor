# Form filling

Status: **every stage is built.** F1 was released as version 0.12.1 on 2026-12-26. F2
and F3 were released together as version 0.12.4 on 2026-12-27, and 0.12.3 was never
published on its own. F4 to F8 are version 0.13.0, which passed every check on
2026-12-27 and was then published. Scott's three decisions are in section 8.

This plan covers filling in the fields of an existing PDF form: text boxes, tick
boxes, radio buttons, drop-downs and the totals a form works out for itself. It
also covers three faults in the released app that damage forms today, and the
component updates that affect this work.

The facts come from three research passes and a fourth pass that tried to
disprove them, all run on 2026-12-26. Two sample forms were used, and both stay
out of the repo:

- **The tax form** is Inland Revenue's IR330. It has 4 pages and 17 fields,
  including a signature box and a reset button.
- **The loan form** is a home loan top up application. It has 7 pages and 313
  fields, drawn as 376 separate boxes and buttons because each radio button in
  a group is drawn separately.

## 1. Fix first: the app damages forms today

**These three faults are fixed (F1, 2026-12-26).** The rest of this section
describes them as they were in version 0.12.0. "What F1 did" at the end of the
section records the fix and what was learned.

| Command | What goes wrong | Checked |
|---|---|---|
| Extract page | The document still open in the app loses its form definition. If it is then saved, the saved file still shows the boxes, but it is no longer a working form. | Reproduced through the app's own code on both samples. The loan form went from 313 fields to 0. |
| Reorder pages | The document loses its form definition in the same way. | Reproduced through the app's own code on both samples. |
| Split | Only the first output file that contains fields keeps them. | Reproduced twice in research. Splitting the loan form into single pages gave 53, 0, 0, 0, 0, 0 and 0 fields. The original pages have 53, 102, 92, 66, 59, 1 and 3. |

Delete, insert and merge keep forms working. When two forms use the same field
name, the second copy is renamed.

The cause of the Extract page and Split faults is in PyMuPDF 1.28.0, and version
2.3 fixes both. Version 2.3 does not fix Reorder. All three can be fixed in
`src/pdfcore/pages.py` without an upgrade:

- **Extract** should copy from a separate, temporary copy of the document, so
  the open one is never touched. It must also keep the fields of every page when
  several pages are extracted.
- **Split** should open the source file again for each output file.
- **Reorder** should read the form definition before the pages are rearranged
  and put it back afterwards. The box registry is already preserved this way in
  the same function. Research confirmed that putting it back restores the form
  and its totals.

### What F1 did

Reorder works as planned. It also puts back the form's shared scripts, which
were being lost in the same way and which totals can depend on.

Extract and Split use a separate copy, as planned, but they no longer use
PyMuPDF's page copier (`insert_pdf`) for forms. They cut the copy down to the
wanted pages and keep the original form objects. The planned approach passed on
field counts, but testing found three more faults in the page copier:

- When one field appears on several pages, the output file also contained the
  whole of the pages that were not selected. They were hidden, but their content
  was still in the file.
- When the pages were copied one at a time, a field shared between them was
  renamed on the later page.
- The order in which totals are calculated was not kept. Splitting the loan form
  changed it on page 5, which has 18 of the 21 totals.

Documents without a form still use the page copier, exactly as before.

`tests/test_form_pages.py` saves and reopens a generated form after every
command. It also covers password protection, undo and redo. Both sample forms
kept every field, value and calculation order through all three commands. The
checks read the files with PyMuPDF. Nothing was opened in Acrobat.

F1 also turned up these points:

- **PyMuPDF garbles a protected document if it is asked for an unprotected
  copy.** The next protected save of the open document then has unreadable field
  names and values. Any copy of an open document must keep its protection and be
  unlocked with the password, as undo snapshots already do.
- **Signing had this fault too. It was fixed on 2026-12-26, in version
  0.12.2.** Signing a protected form and then saving the
  original document garbled the original's field names and values. `save_signed`
  in `src/pdfcore/document.py` now makes the unprotected version from a temporary
  copy, as Extract does. The signed copy is still unprotected by design. The
  tests cover both kinds of password protection, both ways of saving, and undo
  snapshots. No other code makes an unprotected copy of an open document.
- Saving with changed or removed protection leaves the open document in the same
  bad state. The app is not affected, because it closes and reopens the document
  after every successful save. Any new code that saves and then carries on with
  the same open document would be.
- Split still refuses a file that needs a password to open, as it did before.
- Version 0.12.1 was built from the F1 work alone. The fix for overlapping images
  (pull request 8) followed in version 0.12.2.
- Insert and Merge still use the page copier. They were not changed or
  re-tested against the three extra faults above.

## 2. What the first version does

1. Fields can be filled as soon as a document opens. Edit mode is not needed.
   Fillable fields get a light tint so they are easy to see.
2. Clicking a text field opens an editor in place. Tab accepts the entry and
   moves to the next field, and Shift+Tab moves back. Enter accepts the entry in
   a single-line field and starts a new line in a multi-line one. Esc cancels.
   Clicking away accepts.
3. One click changes a tick box or radio button. A drop-down opens its list.
4. Totals update when a field is accepted.
5. Each accepted field is one undo step, including any totals it changed.
6. A refused entry keeps the old value, and the app says why in plain words, such
   as "This box takes numbers only".
7. A form's own reset button works, after a confirmation, as one undo step.
8. Printing includes the filled values and leaves out anything the form marks as
   not for printing, such as the reset button.

These are left out of the first version:

- Creating or redesigning form fields.
- Filling a form that somebody has already signed. Section 5 gives the reason.
- Buttons that send the form somewhere or open a program. The app says it does
  not support them.
- XFA forms, an older Adobe format. The app detects them and says the form needs
  Acrobat.
- Importing or exporting form data.

## 3. Facts the design stands on

### Totals

- PyMuPDF 1.28.0 can already work out the totals. MuPDF, the engine inside it,
  includes a script engine that is switched off by default. With it on, all 21
  totals on the loan form were correct after saving and reopening.
- PyMuPDF 2.3 adds its own command for this, `recalculate_form()`. It must not
  be used. On the loan form it fails with an error after removing the displayed
  text of every total.
- MuPDF's own helper scripts have three faults that users would hit:
  - A number field cannot be cleared once it is filled. Standard date fields
    have the same fault.
  - A typed thousands comma is refused.
  - A drop-down left on "Choose..." makes the total that depends on it save as
    the text "NaN". This happened to 18 of the 21 totals on the loan form.
- A short replacement script fixed the clearing and "NaN" faults in testing. It
  does not yet cover date fields. Commas need to be removed by the app before
  the value is stored.
- A blank counts as zero in totals. PDF.js (used by Firefox) and PDFium (used by
  Chrome) do the same, so the app should not change it.
- MuPDF does not round totals before storing them. One total was stored as
  59.849999999999997 and displayed as 59.85. Totals that land on exactly half a
  cent may differ from Acrobat. That has not been compared.
- A script that never ends was stopped in about 0.05 seconds. Only one hostile
  script was tried, so this was not a security review.

### Writing values

- PyMuPDF's usual method, setting `widget.field_value` and calling
  `widget.update()`, must not be used. It cannot clear a text field, it does not
  run the form's rules, and it rewrites border and font settings that have
  nothing to do with the value.
- The lower-level MuPDF calls work and are the ones to build on. They are
  `pdf_set_text_field_value`, `pdf_toggle_widget`, `pdf_calculate_form`,
  `pdf_update_page` and `pdf_reset_form`.
- Those calls do not check anything. They will write to a read-only field, go
  past a field's maximum length, and ignore a document's permissions. The app has
  to do those checks.
- The stored value and the displayed text are different things. A field can
  store 12.5 and display 12.50. The editor must open with the stored value.
- Some drop-downs store a different value from the one they show. "Weekly" on the
  loan form stores 4.333333. These need a two-step write, which was tested and
  gave correct totals.
- Form scripts have to be running whenever a field is filled. Three date fields
  on the loan form are marked "do not print" until their own script clears that
  mark. If scripts are off, the filled date could be missing from the printout.

### Tab order

Both samples ask for Tab to follow the order in which the fields are stored.
That order differs from top-to-bottom for most fields on the two loan form pages
that were compared. The app should follow stored order, and sort by position only
when a page asks for row or column order.

### Māori text

PyMuPDF 1.28.0 draws a value containing macrons, such as "Māori", too low in its
box, so the bottom is cut off. The stored value is correct. Version 2.3 draws it
properly. The fix is probably in version 2.0 onwards, but versions 2.0 to 2.2
have not been run. The app should not release form filling for New Zealand forms
with this fault in it.

### How the app treats fields today

- The text editor sees a filled value as ordinary page text. Editing it prints a
  second copy and leaves the field as it was.
- Undo snapshots, page coordinates and rotated pages already work with form
  fields.
- Printing already draws fields, but it also prints the ones marked "do not
  print".

## 4. Design

### Engine: a new `src/pdfcore/forms.py`

This module holds all the form logic and never imports Qt. It provides:

- A list of the fields on a page, with each field's type, stored value, box,
  choices, maximum length, and whether it is read-only or required.
- One function that fills a field. It checks the entry, stores it, recalculates
  the totals, redraws what changed, and returns the list of affected pages. If
  the form refuses the entry, it says so.
- A function that resets the form.
- The replacement script for MuPDF's faults, kept as one constant.

Scripts are switched on only when the first field is filled, never just because
a file was opened. Undo, redo and save reopen the document, which switches them
off again, so the fill function must make sure they are on every time.

The fill function must never save "NaN" into a form.

### Screen: `src/pdfapp`

- Editors float over the page, using the same pattern as the existing text
  editors. They are new widgets because Enter and Tab behave differently here.
- Qt has its own PDF module, but it has no form support and did not draw the
  filled values in testing. It is not used.
- Clicks on a field go to the form editor in both Markup mode and Edit mode. The
  text editor ignores anything inside a field's box, as it already does for
  comments. Search, copy and Extract Text still include filled values.
- Every fill goes through the existing undo stack. All affected pages are
  redrawn, because a total can be on a different page from the field that
  changed it.
- Filling depends on the document's "form filling" permission and not on its
  "editing" permission. A protected form can allow filling alone.
- When printing, fields marked "do not print" are hidden for the print and then
  put back, as comments are today.

### What F4 did

F4 was built on 2026-12-26 on the branch `feat/form-filling`. The engine is
`src/pdfcore/forms.py`, with thin wrappers on `PdfDocument` (`form_fields`,
`fill_field`, `reset_form` and so on). Its tests are `tests/test_forms.py`, and
`tests/form_builder.py` makes the forms they use.

The facts in section 3 were checked again on PyMuPDF 2.2. They still hold, except
that macrons are now drawn whole. These further facts were found:

- MuPDF's own reset does nothing when a button lists no fields and says "all
  except these". The tax form's RESET FORM button is stored that way. The engine
  resets each field itself.
- MuPDF draws the stored value of a drop-down ("4.333333") and not the choice it
  stands for ("Weekly"). It never shows which rows of a list box are chosen. It
  recolours every number black. The engine corrects all three.
- Text with a macron takes a different drawing route in MuPDF. On that route it
  ignores the cells of a comb field, ignores automatic text size, and wraps a long
  entry onto a second line that nobody can see. The engine draws such a line small,
  measures it, and then gives it its real size.
- MuPDF redraws a form's own tick marks in its own style unless told not to.
- Reading signatures through PyMuPDF's normal list of fields took about 0.2 seconds
  on the loan form and was asked before every entry. It now uses the low-level list.
  Filling one field of the loan form takes about 0.05 seconds.

These choices were made where the plan left them open:

- **Permission.** Filling is allowed when the document grants either "fill in
  forms" or "comment", because the PDF standard says each of them allows it.
- **Numbers.** "$1,234.50" is stored as 1234.50. In a percentage field, "50%" is
  stored as 0.5 and "0.5" means 0.5 as well.
- **Totals.** Anything that is not a number counts as zero, results are rounded to
  six decimals, and half a cent rounds up. Acrobat's rules are the same in public
  descriptions of them. F5 compares the results.
- **Broken sums.** A total whose script gives no number is left blank.
- **A form's start-up scripts** run once, when the first field is filled, because
  fields may need functions they define. Any answer they try to change is put back.
- **Password boxes and boxes that attach a file** are not filled, and the app says
  why.
- **Adobe's "Reader may save this form" seal** is removed when a field is filled.
  Any other program's save breaks that seal, and Reader then refuses the file.
- **An entry too long for its box** is accepted and reported, so the screen can say
  so.
- **Buttons** other than reset are refused with a reason for each kind.

The tests cover everything listed in section 7 and the untested items from section
9: list boxes, several choices, radio buttons that switch together, and day-first
dates. All 21 loan form totals match sums that the test works out separately, both
with the drop-downs chosen and with them left on "Choose...". Every fillable field
of the loan form is filled, saved, reopened and reset.

1626 tests pass, 4 are skipped, and only the known one fails.

### What F5 did

Copies of both forms were filled by the engine and opened in other programs. The
details are all made up. They include macrons, dates, totals and a field that was filled
and then cleared. The scripts are `scripts/hands_on/fill_forms.py`, `browsers.py` and
`acrobat.py`. No fault was found in our engine.

- **Firefox** showed all 391 filled boxes (15 on the tax form and 376 on the loan form)
  with the values we stored.
- **Chrome** does not tell a script what is in its form boxes, so its pages were checked
  as pictures. They matched.
- **Acrobat Reader** opened every page of both forms with nothing in the way. Values,
  macrons, one-letter-per-box dates, ticks and totals looked right.
- **A number was changed in Acrobat.** 98765.43 was typed into the first asset value on
  the loan form. Acrobat's own total became 112,625.73. That copy was saved from Acrobat
  and compared with the same change made by our engine. All 376 boxes had the same value.

About twelve seconds after it opens, Acrobat asks to be made the default PDF program.
That is a question about the user's settings, so the script never answers it. It opens
each page in a fresh copy of Acrobat and closes it before the question comes. If the
question does appear, the script stops and reports what was not checked.

Acrobat sometimes crashed as it closed when it was closed and opened again quickly. This
is not caused by our files. Five files were each opened and closed 12 times. The original
tax form, which our app had never touched, crashed it twice. The original loan form
crashed it once, a re-saved copy of the tax form four times, our filled tax form once, and
a drawing with no form never. The fault was in one of Acrobat's own parts each time. The
script now waits until Acrobat has really gone before it opens the next page. A crash
while a page is open still counts as a failure.

### What F6 did

F6 was built on 2026-12-26. The screen side of form filling is
`src/pdfapp/form_filling.py`. Each open document has one `FormFiller`, reached as
`view.forms`. Its tests are `tests/test_ui_forms.py`.

It does everything in section 2. These points were not in the design:

- A fill goes on the undo stack only when it changed something. A refused entry or
  one that changes nothing is not pushed, because a push throws away everything that
  could be redone. `DocumentView.push_finished` takes a change that has already been
  made, with the snapshot from before it.
- One fill can change several pages. Only those pages are redrawn.
- The text editor no longer sees the values in form fields. Search, copy and Extract
  Text still do.
- Something typed but not accepted yet counts as an unsaved change. It is accepted
  before the app saves, prints, signs, closes or changes page.
- MuPDF draws an orange "SIGN" tag in every empty signature box. The tag is not in the
  file. It is shown on screen as a prompt, and is left out of printing, search and
  Extract Text.
- After a save, every object number in the file can change. The app now drops its
  stored page details and selections after a save. Before this, moving a picture after
  deleting a page and saving could put a different picture in its place. That fault
  was in every release, and its fix ships in 0.12.4.

These choices were made where the plan left them open:

- Tab goes from the last box of the form back to the first.
- When Tab or Enter leads to a refusal, the box stays open with the typed text so it
  can be put right. Clicking away drops the entry.
- Two quick clicks on a tick box change it once.
- Changing a drop-down with the arrow keys is one step, stored when the box is left.
  A choice made in the open list is stored at once.
- A list that allows several choices is stored when the box is left.
- Clicking a read-only box says why it cannot be filled in, and its text can still be
  selected.
- Only boxes that can be filled or signed are tinted.

Both forms were filled from start to finish in the packaged app with real mouse and
keyboard input on 2026-12-27. All 376 boxes of the loan form were filled, 332 of them
reached with Tab, and all 21 totals were right. The script also covers refused entries,
undo and redo, reset, save and reopen, printing, both themes, zoom, a page turned
sideways, and a protected form that allows filling but not editing.

One small fault in appearance was left alone. On a page turned sideways, the "SIGN" tag
in an empty signature box is drawn stretched along the box. MuPDF draws the tag, it is on
screen only, and clicking it works.

### What F7 did

F7 was built on 2026-12-26. Its tests are `tests/test_sign_form_box.py`. Clicking an
empty signature box opens the Sign window. The signature goes in that box, with or
without an image. `sign_pdf_bytes` accepts an image without a rectangle when the named
box already exists and is empty. The signed copy opens in its own tab, with every box
locked and the reason given.

- A second person can sign another empty box in a form that is already signed. That
  adds to the file, so the first signature stays valid.
- A protected form that does not allow editing is not signed. The signed copy would
  lose the protection, so the app asks for the document to be unlocked first. The Sign
  menu already had this rule.
- The filled tax form was signed both ways with a generated certificate, and the
  signature was valid each time. The hands-on script repeats this in the packaged app,
  and checks that the signed copy's boxes are locked with the reason given.

### What the review found

Four reviewers went through the whole change on 2026-12-26, and each finding was
reproduced before it counted. They confirmed 27 faults. All are fixed, and each one
that could be tested has a test that fails without its fix. The tests are in
`tests/test_form_entries.py`, `tests/test_form_pages.py`, `tests/test_ui_forms.py`
and `tests/test_sign_form_box.py`. The four listed above ship in 0.12.4. These are the
main ones in form filling:

- **An entry still being typed could be lost.** Page commands, highlighting, Undo,
  Find next and Extract page now store it first. Closing, printing and signing stop
  if the form refuses the entry, and the reason stays beside the box.
- **A drop-down that allows typing completed the entry by itself**, so "1" was stored
  as "10".
- **Unlocking a protected document did not open its form** until it was reopened.
- **A second signature could break the first.** The first signer's box can lock the
  whole document. The app now checks the signed copy before writing it, and refuses.
- **MuPDF's own copies of Adobe's form scripts have mistakes.** Two-digit years lost
  their zero, afternoon times were refused, and dates typed as digits only were
  misread. The engine replaces those scripts.
- **A form that uses a comma as its decimal mark** showed and took numbers with a full
  stop. The number is still stored with a full stop, as Acrobat does.
- **A total whose script fails** kept its old value. It is now left blank.
- **Text that grows during an edit could be drawn over a form box.** The app now treats
  a form box like other text and refuses.
- **A picture renamed to .pdf** crashed parts of the app. It is now refused with a plain
  message when it is opened.
- **Boxes stored inside the page instead of as separate objects** cannot be filled
  reliably, so the app says so. No such form has been seen outside our own tests.

Two more reviewers then tried to break those fixes, and found 21 smaller faults.
Three were caused by the fixes. All are fixed, with tests in
`tests/test_form_recheck.py` and at the end of `tests/test_ui_forms.py`. These are
the ones worth knowing about:

- **A read-only box is blanked only when its script should have set a figure and
  failed before doing so.** The first version of this rule also wiped a figure the
  script had already worked out, and boxes that aren't totals.
- **Some forms keep a field's value on its boxes and not on the field.** A new entry
  there was reported as saved but the old one stayed. The value now moves up to the
  field, and every box shows the new one. This covers totals as well.
- **In a plain box, "(500)" and "500-" count as minus 500 in a total.** Acrobat reads
  "(500)" as plus 500. We chose what the writer means. Boxes set up for numbers refuse
  that spelling, so this only affects forms that add up plain text boxes.
- **Unlocking a document closed the open box and lost its entry.** The entry is now
  stored first.
- **Signing could still go ahead after a refused last entry** when it was started by
  clicking the signature box or drawing an area. That click now only shows the reason.

A third review looked only at the fixes above and at the printing change. It found 12
more real faults, each confirmed by a second reviewer and fixed with a test. Two were in
printing and are fixed in 0.12.4 as well: a page redrawn during a print lost its comments
on screen, and a file opened from Explorer during a print could put its password prompt
behind the progress box. The rest were in form filling:

- A total could keep an old figure, or show a part-sum or 0, when its script failed. It
  is now blank unless the script had finished working the figure out. A grand total that
  reads a blank subtotal is blank too.
- A value held only on a field's boxes counted as zero in the totals.
- A total saved by another program with formatted text went on showing the old figure.
- A name such as "Null" was wiped from the boxes that repeat it.
- "SIGN" printed on a turned page could not be found by searching.
- With the undo history full, Undo stored an unfinished entry instead of taking it back.
- A search still waiting to start could close a form box in the middle of a word.

The final checks ran on the packaged 0.13.0 build on 2026-12-27:

- All 25 hands-on scenarios passed in one run (447 checks), including the 17 from
  0.12.4. The script was again shown to fail when given a wrong expected result.
- The Acrobat, Chrome and Firefox checks passed.
- 1963 tests passed, 4 were skipped and only the known one failed.
- Every screenshot was looked at.

One limit remains. If a script builds the names of the fields it adds up inside a loop,
the app cannot tell that one of them failed, so that grand total is not blanked.

## 5. Signing

The rule for the first version is fill first and sign last.

- The app's normal save rewrites the whole file, which always breaks an existing
  signature. Keeping one valid would need a separate way of saving.
- Even with that, the signature checker the app uses (pyHanko) reports tampering
  when a radio button or a total changes after signing. With form scripts on, it
  reports tampering for any change at all.
- Certain signatures also forbid some or all later changes.

So when a form already holds a signature, its fields stay locked and the app
explains why. An empty signature box does not count as a signature.

The existing signing code can already sign into a form's own empty signature
box. It was tested on a flattened copy of the filled tax form, which is what the
app's signing already produces, and the signature checked as valid. F7 did the
screen work and the small engine change that lets a signature image be used there.

## 6. Component updates

The full test suite was run in a separate copy of the project. There are 1,386
tests. One fails before any update, and the project notes already put that down
to a sample file that was changed locally.

| Set | Passed | Skipped | Failed |
|---|---|---|---|
| Current versions | 1381 | 4 | 1 |
| Low-risk set | 1381 | 4 | 1 |
| PyMuPDF 2.3 only | 1377 | 4 | 5 |
| Newest version of everything | 1377 | 4 | 5 |

### The low-risk set

| Component | From | To | Reason |
|---|---|---|---|
| Pillow | 12.3.0 | 13.0.0 | Fixes about 40 published security problems. The app is only exposed through image files a user picks. |
| pyHanko | 0.35.2 | 0.38.2 | Handles tampered signed files more strictly. Its version range in `pyproject.toml` must change. It adds the aiohttp package, which must go in NOTICE. |
| cryptography | 49.0.0 | 51.0.1 | Brings a newer OpenSSL. It reads certificates more strictly, so try the real signing certificate once. |
| PySide6 | 6.11.1 | 6.11.3 | Fixes security problems and a crash. |
| PyInstaller | 6.21.0 | 6.22.3 | Routine update. The packaged app built and ran. |
| pytest | 9.1.1 | 9.2.0 | Routine update. |

The packages these bring with them (lxml, urllib3, certifi and
pyhanko-certvalidator) move at the same time. The tested set also included
PyMuPDF 1.28.2, which fixes none of the faults in this plan, so PyMuPDF can stay
at 1.28.0 until F3.

The next release should also be built on Python 3.13.17, because the installed
3.13.3 is well behind on security fixes. "What F2 did" below has the result.

Three updates should wait. PySide6 6.12.1 passes the tests but offers this app
nothing yet. Ruff 0.17.8 would fail the format check on an existing document.
Tesseract 5.5.6 needs changes to the packaging script, so it is a separate job.

### What F2 did

All the updates in the table above are in, and the app is built on Python
3.13.17. PyMuPDF stays at 1.28.0. The work was done on 2026-12-26.

| Setup | Passed | Skipped | Failed |
|---|---|---|---|
| Before (Python 3.13.3, old versions) | 1408 | 4 | 1 |
| After (Python 3.13.17, new versions) | 1408 | 4 | 1 |
| After, with two new signing tests | 1410 | 4 | 1 |

The one failure is the known one each time. The "after" runs split the suite into
parts that ran at the same time, and the totals show that every test ran.

The packaged app passes its existing checks. It also passes a new one that signs
a copy with a generated certificate and then verifies the signature.
`scripts/build.ps1` now runs that check on every build, because nothing tested
signing in the packaged app before.

These points came up along the way:

- **pyHanko no longer uses requests, urllib3, charset-normalizer or PyYAML.** It
  uses aiohttp and that package's own dependencies instead. The planned urllib3
  2.8.1 is therefore not installed, because nothing needs it. NOTICE has been
  changed to match.
- **Python 3.13.17 was not installed in the normal way.** The python.org
  installer is expected to replace the 3.13.3 already on this computer, and the
  old environment depends on that one. This was not tried. The signed python.org
  packages were unpacked instead, into
  `%LOCALAPPDATA%\Programs\Python\Python3.13.17`. Windows does not know about
  that copy, so `python` and `py` still start 3.13.3.
- The old environment is kept as `.venv-3.13.3`. It can be deleted once 0.12.4 is
  published.
- `scripts/build.ps1` stops at the known test failure on this computer. The lint
  and test scripts were run separately first, and the build was then run with
  `-SkipTests`.
- The new versions add about 1 MB to the installer.

Not checked yet: signing with the real certificate, resizing and docking the
window, printing to a real printer, and the dropdown buttons. Scott will try
these in the 0.12.4 build instead, because 0.12.3 was never published on its own.

### PyMuPDF 2.x

This is what was known before F3. "What F3 did" below has the result.

There are two strong reasons to move from 1.28.0. It fixes the macron fault. It
also fixes a fault where deleting text can leave the text in the file, slightly
moved, although the app reports it as deleted. That one affects text drawn in a
particular way, and it matters if somebody deletes something confidential.

Version 2.3 has costs:

- It adds about 85 MB to the packaged app.
- It can cut one paragraph into two when a very small character sits in the
  line. PyMuPDF has closed that report as "not planned". The sample files are
  not affected.
- Moving a stretched square image changes its shape, which needs a code fix.
- Four tests fail. Two need a one-line change in `comments.py`, and two need new
  expected values or a different test image.

Version 2.2 may suit the app better. The paragraph fault reportedly does not
affect it. What it lacks is the fix for Extract and Split, which section 1 fixes
in our own code. Nobody had run 2.2 when this was written, so F3 tested both before
choosing.

### What F3 did

**The app moves to PyMuPDF 2.2.** The work was done on 2026-12-26. All three
versions were run on Python 3.13.17 with every other component the same.

| Check | 1.28.0 | 2.2 | 2.3 |
|---|---|---|---|
| Test suite before any code change | 1410 passed, 4 skipped, 1 failed | 1408 passed, 4 skipped, 3 failed | 1406 passed, 4 skipped, 5 failed |
| "Māori" and "Whānau" drawn whole in a field | No, cut off | Yes | Yes |
| Deleted text gone, in 10 ways of drawing it | 3 | 9 | 9 |
| Paragraph stays whole with a tiny character in or at the end of a line | Yes | Yes | No, when it ends the line |
| Moving a stretched image keeps its shape | Square images only | No | No |
| Form protections from F1, both sample forms | Pass | Pass | Pass |
| Loan form totals right after saving and reopening | 21 of 21 | 21 of 21 | 21 of 21 |
| Signing, password protection, undo and text recognition tests | Pass | Pass | Pass |
| Packaged app on disk | 343 MB | 431 MB | 431 MB |

The one failure on 1.28.0 is the known one, and it is included in the other two
counts. The totals were checked with the low-level calls in section 3 and
compared with the same sums worked out separately. `recalculate_form()` was not
used. The two single-instance tests that also failed once on 2.2 did so because
two suites were running at the same time. They pass when run alone.

A paragraph is also cut when a tiny character *starts* a line. All three
versions do that, so it did not affect the choice.

**Why 2.2.** Everything 2.3 fixes for this app, 2.2 fixes too, and 2.2 does not
split paragraphs. 2.3's own fix for Extract and Split is not needed, because F1
fixed those in our code. They are the same size.

#### Faults found in both new versions

Deleting anything makes MuPDF rewrite the whole page. In 2.2 and 2.3 that rewrite
has three faults. The research passes had not found them:

1. **Deleted text could still survive.** When a page sets its line spacing in one
   particular way, the lines after it moved up, and a deleted line stayed in the
   file. Version 1.28.0 has this fault in more cases.
2. **Bold text got about three times heavier** after any deletion on the page.
   Word makes some bold text by outlining it with a thin line, and the line's
   width was lost. It happens in `sample_lists.pdf`. Version 1.28.0 does not do
   this. It is PyMuPDF issue 5228.
3. **Text beside an edit could be printed twice**, slightly shifted, when a box
   laid over a line of embedded text was deleted. Version 1.28.0 does not do
   this. It is PyMuPDF issue 5201.

All three are fixed in a new file, `src/pdfcore/redaction.py`. It restates the
affected instructions in a form MuPDF handles, checks that the page still draws
exactly the same, and only then deletes. If the check fails, it leaves the page as
it was. Every deletion in the app now goes through it. The extra time is about
0.2 seconds on a busy form page. On an extreme test page with 300,000 drawing
operations, a deletion takes about 3 seconds longer. Upstream has fixed faults
2 and 3 for a later release, so parts of the file can go one day.

The check on real documents deleted up to 24 pieces of text per page across
every sample, and also laid a small box over a line and deleted it. After the
fix, the totals for text, position and appearance on 2.2 are the same as on
1.28.0 for every sample.

#### Other changes

- Moving, turning or resizing a stretched image now keeps the shape it is shown
  at. This also fixes stretched images that are not square, which 1.28.0 got wrong.
- Two existing tests changed: `test_available_width_capped_by_an_image` and
  `test_available_width_stays_generous_over_an_image`. Their expected values are
  the same. Their test picture is square and relied on 1.28.0 stretching it to
  fill a wide space, so they now ask for that directly.
- New tests are in `tests/test_redaction.py` and at the end of
  `tests/test_imageedit.py`. The ones for the macron, deleted text and stretched
  image faults were run on the old code first, and failed.
- PyMuPDF now brings a page-layout analyser with it, which this app does not use.
  That is where the extra size came from. It is now left out of the package.

#### Checking that deleted text is really gone

The step in `redaction.py` gives up on a page it cannot read, or when its rewrite
would change the page. The deletion then used to go ahead without the protection
and without a word. On such a page MuPDF can still leave the text behind.

Every text deletion, edit, move and restyle now checks the page straight after
the removal and before anything is put back. It counts each character the page
draws, including text outside the visible page. No character may appear more
often than it did before, less the ones removed. Counting is what allows for the
same words elsewhere on the page. If any text is left, the app undoes the change
and says the text couldn't be fully removed.

The new tests failed on the code before this change. Two of them force the step
to give up: one with a page it cannot read, and one with a rewrite that changes
the page. On the sample files, every edit to page text still goes through as
before. The only refusals are 24 attempts to delete a value inside a form field
(23 on the loan form and 1 on the tax form), which the app used to report as
deleted although the value stayed.

The check looks at what the page draws. It does not search the rest of the file,
such as the document's title or bookmarks.

#### Leaving out the page-layout analyser

PyMuPDF's page-layout analyser is no longer in the packaged app. NumPy, PyYAML and
psutil went with it, because nothing else in the app uses them. The full test
suite also passes with all of them blocked, apart from the single-instance
tests, which were not part of that run, and the one known failure.

| | 0.12.3 (PyMuPDF 1.28.0) | PyMuPDF 2.2, everything in | 0.12.4 |
|---|---|---|---|
| Installed app | 343 MB | 431 MB | 350 MB |
| Installer | 94 MB | 139 MB | 95 MB |
| Portable zip | 137 MB | 191 MB | 138 MB |

#### The 0.12.4 build

1469 tests pass, 4 are skipped and only the known one fails. All four checks on the
packaged app pass: opening and printing, text recognition with and without a
misleading Windows setting, and signing.

This build was replaced by the rebuild below and was never published.

#### The rebuild, and a fault found by the hands-on script

The hands-on script (`scripts/hands_on.ps1`) replaces Scott's own check of this
build. It drives the packaged app with real mouse and keyboard input. Scott's real
certificate was tried on 2026-12-26 with the code on main, and the signature was
valid.

The script found a serious fault that every release has had. Editing or moving text
in a standard font turned each dash, curly quote, euro sign or macron into a dot,
with no warning. PyMuPDF does this to every character above U+00FF. The fix is in
`src/pdfcore/glyphs.py` with tests in `tests/test_text_characters.py`:

- Characters that Windows' own set holds (dashes, quotes, the euro sign) are sent
  as their codes, so the font stays as it was and nothing is embedded.
- Text with any other character, such as a macron, goes into the matching Windows
  font, which is embedded.
- A character that no font on the computer has is refused before anything changes.

The script and the tests around it found more faults that people using 0.12.2 have.
All of them are fixed in 0.12.4:

- Deleting a text box that a comment partly covered could remove other lines.
- Any edit to a tightly set bullet list was refused, and a list emptied of its text
  left a stray bullet.
- Moving a picture after deleting a page and saving could place a different picture.
- Text still being typed when the file was saved was left out of the file.
- A landscape page could print on portrait paper when a different printer was picked in
  the Windows print window.

A review of the whole change then found four more, which are also fixed in 0.12.4:

- Word writes square and arrow bullets in a symbol font (Wingdings and others). Editing
  or moving such a line turned the bullet into a dot or a stray symbol. The app now
  reads those symbols as the ordinary character that looks the same, and writes that.
- An indented list moved further right each time it was edited.
- Ctrl+Delete deleted the whole page while text was being typed. It now deletes the
  next word, as it does everywhere else in Windows.
- A command that was waiting for a click on an image or a comment when the file was
  saved could act on a different one afterwards. A save now cancels it.

The complete run on the packaged app then found five more, fixed in 0.12.4 as well:

- Text written in an embedded font read back with a different hyphen, so no program
  could find "C-Thru" by searching once a macron had been added to that text.
- After an edit was finished, keys such as Page Down and Ctrl+Delete did nothing until
  the page was clicked.
- Esc did not cancel a tool chosen from a menu until the page was clicked.
- A bulleted line could wrap in the middle of a word while it was being edited.
- Printing to Microsoft Print to PDF froze the window for about five seconds. Drawing
  less detail was tried first and did not cure it. Windows takes 2 to 7 seconds to close
  that kind of job, even for a blank page. The app now closes it in the background, and
  a longer job shows its progress and can be cancelled. The first version of that fix
  passed a test that used a stand-in printer and failed on the real one, so there is now
  a test that prints to the real PDF printer.

One more was new since 0.12.2 and was caught before release: PySide6 6.11.3 left the
page number box in the toolbar blank.

**The tests were slowing Windows down.** Each test run left twelve icon fonts loaded
until the user signed out, and 516 copies had built up. That made every program slow to
start. `tests/conftest.py` now prevents it, and the leftovers were unloaded.

The same work found that making a signed copy renumbered the open document, so text
typed into the original afterwards could come out garbled. The copy is now made
from a separate document.

**0.12.4 was published on 2026-12-27.** All 17 hands-on scenarios passed on the final
build in one run, and the script was shown to fail when given wrong expected results.
1621 tests passed, 4 were skipped and only the known one failed. Both files were
downloaded from GitHub afterwards and matched the tested ones. Nothing was printed on
paper, because the script prints only to Microsoft Print to PDF.

GitHub's own test run failed for that release, with four failures about the mouse
pointer and selecting. The app was not at fault. A test that pressed Ctrl left Qt
believing the key was still held, which misled later tests. The local runs had been split
across eight processes, which hid it. `tests/conftest.py` now lets go of the keys after
every test. A release needs one run of the whole suite in a single process as well.

#### Still open

- A value shown inside a form field cannot be deleted with the text tools. The app
  now says so. F4 and F6 deal with it by keeping the text editor away from fields.
- Deleting or editing text underneath a comment used to copy the comment's words
  onto the page itself. This is fixed on main and ships in 0.12.4.
- PyMuPDF has open reports of deletion missing a letter with one unusual kind of
  font (issue 4944), and of hidden text making later text invisible (issue 5314).
  Neither was seen in the samples. Neither was tested here.

## 7. Milestones

Each milestone is a separate change with its own tests, committed when green.

| Code | What gets done | Finished when |
|---|---|---|
| F1 (done 2026-12-26) | Fix Extract, Split and Reorder. | Tests save and reopen a generated form after each command, and every field is still there, both in the output and in the open document. |
| F2 (done, released in 0.12.4 on 2026-12-27) | Install the low-risk updates and Python 3.13.17. | The full suite matches the current result, the packaged app passes its checks, and signing works with the real certificate. |
| F3 (done, released in 0.12.4 on 2026-12-27) | Compare PyMuPDF 2.2 and 2.3, then upgrade to the better one. | Macrons draw correctly, deleted text is really gone, stretched images keep their shape, the full suite passes and the packaged size is recorded. |
| F4 (done 2026-12-26) | Build the form engine, `forms.py`. | Every field type fills, clears, saves and reopens correctly. All 21 loan form totals are right, including with drop-downs left unchosen. |
| F5 (done 2026-12-27) | Check files filled by the engine in Acrobat Reader and a browser. | Values, totals, dates and macrons look right in both. Any differences are recorded here before the screen work starts. |
| F6 (done 2026-12-27) | Build the screen work: clicking, typing, Tab, undo, permissions and printing. | Both samples can be filled from start to finish using only the keyboard and mouse. |
| F7 (done 2026-12-27) | Add click-to-sign on an empty signature box. | The tax form can be filled and signed in its own box, and the signature checks as valid. |
| F8 (done 2026-12-27) | Update the README, web page, NOTICE and in-app help. The hands-on script takes the place of Scott's own pass, as he asked. | Every check passes again on the final packaged build, including the 0.12.4, Acrobat and browser checks. |

F1 does not depend on anything else and is worth releasing on its own. F4 can
start before F3 is settled, because the low-level calls and the replacement
script worked on both 1.28.0 and 2.3. Form filling should not be released until
the macron fault is fixed.

If neither 2.2 nor 2.3 is acceptable, the fallback is to stay on 1.28.0 and have
the app draw values with macrons itself. That has not been tried.

### Tests

The two sample forms are not in the repo, so tests that use them must skip when
they are missing. The main tests need generated forms that include:

- a text, comb, multi-line, tick box, radio and drop-down field
- a drop-down whose stored value differs from the one it shows
- a sum and a product, with some of their fields blank or unchosen
- a number field and a date field that get cleared
- a value containing macrons
- read-only, required and "do not print" fields
- a document that allows form filling but not editing

## 8. Decisions

Scott made these decisions on 2026-12-26.

1. **F1 is released on its own, ahead of the rest.** People can lose a working
   form today without any warning.
2. **A larger download is acceptable for the PyMuPDF upgrade.** Version 2.3 adds
   about 85 MB to the installed app. F3 still compares 2.2 with 2.3, because size
   is not the only difference between them.
3. **Click-to-sign is in the first release of form filling.** The signing code
   already supports signing into a form's own empty box.

## 9. What is still not known

- Nothing filled this way has been opened in Foxit. Acrobat Reader, Chrome and Firefox
  were checked (see "What F5 did").
- The paid version of Acrobat was not checked. This computer has the free Reader.
- The Tab, Enter and Esc behaviour in section 2 is based on search extracts of
  Adobe's help. The help page itself could not be opened.
- The tax form's signature can no longer be checked if anything is added to the
  file after signing. The app reports "could not be checked", which is accurate.
  Updating pyHanko does not change this.
