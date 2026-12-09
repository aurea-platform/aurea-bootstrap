# 2026.12.2

## Najważniejsze nowości

* Administrator instalacji może zalogować się do Aurea bez przypisania do organizacji. Nowy ekran powitalny umożliwia przejście do ustawień systemu lub utworzenie organizacji i rozpoczęcie jej konfiguracji bez ponownego logowania. W ustawieniach systemu dostępna jest również lista aktywnych organizacji i możliwość tworzenia kolejnych.
* Dodano zaproszenia e-mail do organizacji, również dla osób posiadających już konto w Aurea. Administratorzy organizacji mogą zarządzać zaproszeniami, ponawiać je, anulować i przeglądać ich historię oraz konfigurować domeny. Administrator instalacji może określić blokady domen dla poszczególnych organizacji. Usunięcie użytkownika z organizacji jest teraz jednoznacznie opisane jako usunięcie członkostwa, a istniejące konto można ponownie dołączyć za pomocą zaproszenia.
* Projektant może definiować wspólne opcje wyglądu formularzy procesu w pliku JSON projektu, w tym ustawienia stylowania kontrolek i ich grup. W Modelerze można wskazać plik we właściwościach procesu, a podczas aktualizacji projektu niezależnie aktualizować zasoby i odświeżać konfigurację korzystających z nich procesów. Dotychczasowy wygląd formularzy nie zmienia się automatycznie.

## Usprawnienia i rozwój funkcji

* Dopracowano konfigurator eksperymentalnego źródła danych tabel formularzy opartego na funkcji List. Oddzielono ustawienia źródła, agregatów oraz akcji i filtrów, usprawniono podgląd adresu źródła i walidację mapowań agregatów.
* Usprawniono ocenę gotowości procesów w kreatorze instalacji projektu, w szczególności wykrywanie istniejących list zadań i powiązań oraz konfigurację procesów uruchamianych komunikatem. W trybie DEV można teraz aktualizować projekt bez wybierania formularzy, skryptów ani zasobów, np. w celu wykonania oczekujących migracji bazy danych.

## Zmiany dla administratorów

* Konfiguracja SMTP serwera uwierzytelniania, wykorzystywana m.in. do zaproszeń i resetowania haseł, jest dostępna bezpośrednio w ustawieniach systemu Aurea wraz z możliwością wysłania wiadomości testowej. Pozostaje niezależna od konfiguracji poczty i powiadomień poszczególnych organizacji. Aby przekierowanie po przyjęciu zaproszenia prowadziło do Aurea, należy skonfigurować adres aplikacji (Home URL) klienta `public` w serwerze uwierzytelniania.
* Wprowadzono odrębne dla każdej instalacji klucze szyfrowania zapisanych poświadczeń poczty i licencji oraz tokenów Git. **Aktualizacja istniejącej instalacji wymaga przygotowania kluczy i, jeśli dotyczy, migracji wcześniej zapisanych poświadczeń.** Przed aktualizacją należy zapoznać się z [instrukcją migracji](https://docs.aurea.software/release-notes/upgrade-notes#2026122-installation-specific-encryption-keys). Nowe instalacje nie wymagają dodatkowych czynności.
* Dopracowano rozdzielenie uprawnień administratorów instalacji i organizacji, w tym zarządzanie współdzielonymi integracjami Active Directory/LDAP.

## Poprawki i stabilizacja

* Przywrócono obsługę odwołań między funkcjonalnościami różnych aplikacji, m.in. przekierowań z list do szczegółów procesu, z zachowaniem ograniczeń dostępu i jednoznaczności wskazania funkcjonalności.
* Poprawiono powiadomienia e-mail i webowe o przyznaniu dostępu do funkcjonalności, w tym nazwę funkcjonalności, informacje o nadaniu dostępu i odnośnik. Poprawiono również edycję tekstu wielowierszowego w tabelach formularzy oraz podgląd przypiętych plików PDF.
