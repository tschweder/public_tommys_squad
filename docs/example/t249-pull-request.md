# Task 249 — CSV-Export im deutschen Dialekt (dialect="de")

Acceptance command: python3 -m pytest -q -p no:cacheprovider --continue-on-collection-errors --junitxml=$TOMSQUAD_JUNIT tests/test_csvexport_de.py

Who wrote what: the tests were written by `claude-sonnet-5-5`, the implementation by `deepseek/deepseek-v4.1-flash-1017`.

| Stage | Worker | Profile | Attempts | Tests | Tokens in | Tokens out | Duration |
|---|---|---|---|---|---|---|---|
| 1 test | 1 of 1 | testwriter | 1 | 17 (17 failed) | 42066 | 3531 | 25.2s |
| 2 implementation | 1 of 1 | implementer-small | 1 | 17 (0 failed) | 54504 | 1539 | 21.7s |
| 3 crosscheck | 1 of 1 | crosscheck | 1 | — | 31655 | 1950 | 15.8s |
| 3 strengthen | 1 of 1 | testwriter | 1 | 21 (0 failed) | 28632 | 1100 | 14.7s |
| 3 report | 2 of 2 | reporter | 1 | — | 46241 | 1297 | 17.4s |

Frozen files:

- tests/test_csvexport_de.py 3f49ea8ad4dec749142ec0a6c787de4c77ec2347a3626729c00feb1baa754095

Findings — advisory (they change no verdict):

(none)

Independent review — untrusted model text:

(none)

Reporter's note:

Dialekt "de" in ledger/csvexport.py ergänzt (Semikolon, Kopfzeile number;day;text;account;amount, Beträge via ledger.money.format_de, andere Dialekte -> ValueError); Standardexport unverändert, alle 191 Tests grün, davon 21 in tests/test_csvexport_de.py.



Acceptance criteria — 9 of 9 with a test:

| | Criterion | Tests |
|---|---|---|
| K1 | export_journal(journal) without a dialect, and with dialect=None, returns exactly the text it returns today (header 'number,day,text,account,cents', amounts as ints, ',' separator, '\n' line ends) | `tests.test_csvexport_de::test_k1_default_export_exact_text_with_dialect_none`, `tests.test_csvexport_de::test_k1_default_export_is_unchanged_with_dialect_none` |
| K2 | export_journal(journal, dialect="de") separates the columns with ';' and its first line is 'number;day;text;account;amount' | `tests.test_csvexport_de::test_k2_de_header_and_separator` |
| K3 | in dialect "de" the amount column holds ledger.money.format_de of the line's cents, e.g. 500000 is written 5.000,00 and -500000 is written -5.000,00 and -5 is written -0,05 | `tests.test_csvexport_de::test_k3_de_amount_column_equals_format_de_of_every_line`, `tests.test_csvexport_de::test_k3_de_amounts_use_format_de`, `tests.test_csvexport_de::test_k3_de_small_negative_amount` |
| K4 | in dialect "de" the columns number, day, text and account hold the same values as in the default export | `tests.test_csvexport_de::test_k4_de_other_columns_match_default_export` |
| K5 | in dialect "de" an entry text that contains ';' is quoted, so that reading the output with csv.reader(delimiter=';') gives every row exactly five columns and the original text | `tests.test_csvexport_de::test_k5_de_text_with_semicolon_is_quoted` |
| K6 | in dialect "de" the export still has one row per line plus the header, and ends rows with '\n' | `tests.test_csvexport_de::test_k6_de_one_row_per_line_and_newline_endings` |
| K7 | export_journal(journal, out, dialect="de") writes the same text to the stream out and returns it | `tests.test_csvexport_de::test_k7_de_writes_to_stream_and_returns_text` |
| K8 | any other dialect value (for example 'en', 'DE', '' ) raises ValueError | `tests.test_csvexport_de::test_k8_bad_dialect_writes_nothing_to_the_stream`, `tests.test_csvexport_de::test_k8_other_dialects_raise_value_error[DE]`, `tests.test_csvexport_de::test_k8_other_dialects_raise_value_error[]`, `tests.test_csvexport_de::test_k8_other_dialects_raise_value_error[de ]`, `tests.test_csvexport_de::test_k8_other_dialects_raise_value_error[en]`, `tests.test_csvexport_de::test_k8_other_dialects_raise_value_error[german]` |
| K9 | all existing tests in tests/ keep passing | `tests.test_csvexport_de::test_k9_existing_default_export_behaviour_survives_the_new_parameter` |


Red/green matrix — 21 new tests, 0 changed, 4 red at an assertion (0 of them with the implementation stubbed) and 17 red by a crash; 0 existing tests, 0 of them removed; 21 of 21 green:

| Test | | Base | Red | Green |
|---|---|---|---|---|
| `tests.test_csvexport_de::test_k1_default_export_exact_text_with_dialect_none` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k1_default_export_is_unchanged_with_dialect_none` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k2_de_header_and_separator` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k3_de_amount_column_equals_format_de_of_every_line` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k3_de_amounts_use_format_de` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k3_de_small_negative_amount` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k4_de_other_columns_match_default_export` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k5_de_text_with_semicolon_is_quoted` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k6_de_one_row_per_line_and_newline_endings` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k7_de_writes_to_stream_and_returns_text` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k8_bad_dialect_writes_nothing_to_the_stream` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k8_other_dialects_raise_value_error[DE]` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k8_other_dialects_raise_value_error[]` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k8_other_dialects_raise_value_error[de ]` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k8_other_dialects_raise_value_error[en]` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k8_other_dialects_raise_value_error[german]` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_k9_existing_default_export_behaviour_survives_the_new_parameter` | new | — | crashed | passed |
| `tests.test_csvexport_de::test_strengthen_bad_dialect_message_names_value_and_supported[DE]` | new | — | assertion | passed |
| `tests.test_csvexport_de::test_strengthen_bad_dialect_message_names_value_and_supported[]` | new | — | assertion | passed |
| `tests.test_csvexport_de::test_strengthen_bad_dialect_message_names_value_and_supported[en]` | new | — | assertion | passed |
| `tests.test_csvexport_de::test_strengthen_check_dialect_returns_the_dialect` | new | — | assertion | passed |


Proofs on the changed lines — advisory unless the project sets a minimum:

- coverage of the changed lines: 100 % (18 of 18)
- mutation of the changed lines: 81.2 % (13 of 16 mutants killed)
  - survived: `ledger/csvexport.py:19` 'unknown dialect: ' → ''
  - survived: `ledger/csvexport.py:19` " (supported: None, '" → ''
  - survived: `ledger/csvexport.py:20` return … → return None
- tests against the surviving mutants, by a Worker that did not write the implementation: 4 appended to tests/test_csvexport_de.py. The mutation score was 81.2 % before (13 of 16 mutants killed) and is 100 % after (16 of 16).
  - now killed: `ledger/csvexport.py:19` 'unknown dialect: ' → '' — by `tests.test_csvexport_de::test_strengthen_bad_dialect_message_names_value_and_supported[DE]` and 2 more
  - now killed: `ledger/csvexport.py:19` " (supported: None, '" → '' — by `tests.test_csvexport_de::test_strengthen_bad_dialect_message_names_value_and_supported[DE]` and 2 more
  - now killed: `ledger/csvexport.py:20` return … → return None — by `tests.test_csvexport_de::test_strengthen_check_dialect_returns_the_dialect`


Cross-check — tests appended against the green implementation, then one more implementation round:

- no test added: the cross-check found nothing.


Whole suite against the base commit — advisory: the project's Acceptance convention without a selector, run on the base commit and on the implementation:

- `python3 -m pytest -q -p no:cacheprovider --continue-on-collection-errors --junitxml=$TOMSQUAD_JUNIT`
- 170 of 170 passed on the base commit, 187 of 187 on the implementation
- no regression: every test that passed before passes now


Evidence package:

- root `e8aac41ca8e1f9ca0c67d13151d7c1ecee2d60e616ba38a832f85a8260ed1265` (503 entries, unsigned)
- specification version 1 `f6375be7c2ed`, approved by panel at 2026-12-17T16:13:04.310780+00:00
- base `f0b6200a0e52` → tests `cafec0d37a2f` (red: 17 of 17 failing) → implementation `7eab19f7b581` (green: 17 of 17 passing)
- image `sha256:57d9d555f2cb…`
- package `p336/t249-e1`
- check it: `scripts/verify.sh <package> --repo <repository> --root e8aac41ca8e1f9ca0c67d13151d7c1ecee2d60e616ba38a832f85a8260ed1265`
