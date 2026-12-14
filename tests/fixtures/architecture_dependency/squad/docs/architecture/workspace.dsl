workspace "bmd-bruecke" "Belege lesen, prüfen, kontieren und für BMD NTCS ausgeben." {

  model {
    buchhalter = person "Buchhalter" "Pflegt die Regeldatei, startet den Lauf, importiert die Buchungen in BMD NTCS."
    bmd = softwareSystem "BMD NTCS" "Die Buchhaltungssoftware. Liest buchungen.csv über den Buchungsimport."

    bruecke = softwareSystem "bmd-bruecke" "Kommandozeilen-Werkzeug: ein Ordner mit Belegen hinein, drei Dateien heraus." {
      properties {
        "tomsquad.paths" "tests/**, beispiele/**, docs/**, README.md, DECISIONS.md"
      }

      cli = container "Kommandozeile" "Liest die Argumente, ruft die Teile in fester Folge auf, setzt den Exit-Code." "Python" {
        properties {
          "tomsquad.paths" "bmdbruecke/__init__.py, bmdbruecke/__main__.py, bmdbruecke/cli.py"
        }
      }

      modell = container "Modell" "Beleg, Position, Steuerzeile, Partner, Buchungszeile: die Daten, die alle Teile teilen. Kennt keinen anderen Teil." "Python" {
        properties {
          "tomsquad.paths" "bmdbruecke/modell.py"
        }
      }

      geld = container "Geld" "Decimal, kaufmännisches Runden, Verteilen eines Rests, Zahlen- und Datumsformat. Die eine Stelle für Rundungsregeln." "Python" {
        properties {
          "tomsquad.paths" "bmdbruecke/geld.py"
        }
      }

      regeln = container "Regeln" "Liest und prüft die Regeldatei; findet den Partner zu einem Beleg." "Python" {
        properties {
          "tomsquad.paths" "bmdbruecke/regeln.py"
        }
      }

      leser = container "Leser" "Macht aus einer Datei einen Beleg oder sagt, dass sie nicht lesbar ist. Bucht und prüft nichts." "Python" {
        properties {
          "tomsquad.paths" "bmdbruecke/lesen/**"
        }
        erkennen = component "Erkennung" "Entscheidet aus Dateiinhalt und Namensraum, welcher Leser zuständig ist." "Python" {
          properties {
            "tomsquad.paths" "bmdbruecke/lesen/__init__.py, bmdbruecke/lesen/erkennen.py"
          }
        }
        ebinterface = component "ebInterface-Leser" "ebInterface 4.3, 5.0 und 6.1." "Python" {
          properties {
            "tomsquad.paths" "bmdbruecke/lesen/ebinterface.py"
          }
        }
        cii = component "CII-Leser" "ZUGFeRD / Factur-X als XML." "Python" {
          properties {
            "tomsquad.paths" "bmdbruecke/lesen/cii.py"
          }
        }
        pdf = component "PDF-Leser" "ZUGFeRD-PDF (eingebettete XML an den CII-Leser) und Text-PDF." "Python, pypdf" {
          properties {
            "tomsquad.paths" "bmdbruecke/lesen/pdf.py, bmdbruecke/lesen/textpdf.py"
          }
        }
      }

      pruefung = container "Prüfung" "Entscheidet, ob ein gelesener Beleg gebucht werden darf, und sonst den einen Grund: Pflichtfelder, UID, Währung, Summen, Steuersatz, Partner, Konto, Duplikat. Prüft auch die IBAN." "Python" {
        properties {
          "tomsquad.paths" "bmdbruecke/pruefen/**"
        }
      }

      kontierung = container "Kontierung" "Macht aus einem geprüften Beleg Buchungszeilen: Belegart, Steuerfall, Sachkonto je Position, Split, Vorzeichen, Reihenfolge, Belegnummer, Periodensperre." "Python" {
        properties {
          "tomsquad.paths" "bmdbruecke/kontierung.py"
        }
      }

      zahlung = container "Zahlungsvorschlag" "Macht aus gebuchten Eingangsrechnungen die Zeilen des Zahlungsvorschlags: IBAN, Fälligkeit, Skonto, Hinweis." "Python" {
        properties {
          "tomsquad.paths" "bmdbruecke/zahlung.py"
        }
      }

      ausgabe = container "Ausgabe" "Schreibt buchungen.csv, unklar.csv und zahlungen.csv in Zeichensatz, Trennzeichen und Zeilenende des Vertrags." "Python" {
        properties {
          "tomsquad.paths" "bmdbruecke/ausgabe/**"
        }
      }
    }

    buchhalter -> cli "startet"
    buchhalter -> bmd "importiert buchungen.csv"
    cli -> regeln "lädt die Regeldatei"
    cli -> leser "liest jede Datei"
    cli -> pruefung "prüft jeden Beleg"
    cli -> kontierung "kontiert die klaren Belege"
    cli -> zahlung "erstellt den Zahlungsvorschlag"
    cli -> ausgabe "schreibt die drei Dateien"
    leser -> modell "erzeugt Belege"
    leser -> geld "liest Beträge und Daten"
    erkennen -> ebinterface "übergibt ebInterface"
    erkennen -> cii "übergibt CII"
    erkennen -> pdf "übergibt PDF"
    pdf -> cii "übergibt die eingebettete XML"
    regeln -> modell "erzeugt Partner"
    pruefung -> modell "liest Belege"
    pruefung -> regeln "sucht den Partner"
    pruefung -> geld "vergleicht Summen"
    kontierung -> modell "erzeugt Buchungszeilen"
    kontierung -> regeln "liest Konten und Steuercodes"
    kontierung -> geld "rundet und verteilt"
    zahlung -> modell "liest gebuchte Belege"
    zahlung -> regeln "liest Zahlungsziel und IBAN"
    zahlung -> pruefung "prüft die IBAN"
    zahlung -> geld "rechnet Skonto und Fälligkeit"
    ausgabe -> modell "liest Zeilen"
    ausgabe -> geld "formatiert Beträge und Daten"
  }

  views {
    systemContext bruecke "Kontext" {
      include *
    }
    container bruecke "Teile" {
      include *
    }
    component leser "Leser" {
      include *
    }
  }
}
