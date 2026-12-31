# 2026.12.5

## Najważniejsze nowości

* Standardowa instalacja Aurea zawiera teraz natywny moduł OCR. Można go włączyć, aby odczytywać skany na własnym serwerze, lub nadal korzystać z zewnętrznych usług OCR.
* Zastępstwo można ustanowić bez daty końcowej i zakończyć w dowolnym momencie. Przełożeni mogą zarządzać zastępstwami swoich bezpośrednich i pośrednich podwładnych.
* Strukturę organizacyjną można synchronizować z LDAP niezależnie od sposobu logowania. Przed synchronizacją administrator może sprawdzić, jak Aurea dopasowała konta.

## Zmiany dla administratorów

* W eksperymentalnym panelu rozpoznawania dokumentów można porównać wyniki z oryginałem i przywracać wcześniejsze wersje szablonów. Opcjonalny lokalny model AI podpowiada brakujące wartości i wskazuje odpowiednie fragmenty dokumentu.
* To samo konto może mieć w każdej organizacji inne atrybuty i innego przełożonego. Dane synchronizowane z LDAP pozostają tylko do odczytu.
* Superadministrator może zarządzać członkostwem i rolami użytkowników w każdej organizacji. Organizacje mogą osobno wybierać dostępne języki interfejsu.
* Administrator może włączyć automatyczne wylogowanie po określonym czasie bezczynności w Dashboards. Opcja „Zapamiętaj mnie” jest wtedy niedostępna.
* Dodano eksperymentalny import i eksport menu obszaru roboczego w formacie YAML.

## Usprawnienia i rozwój funkcji

* Projektant może dodać do formularza zadania przycisk „Uzupełnij z dokumentu”. Aurea odczytuje z załącznika np. numer faktury i datę wystawienia. Uzupełnia tylko puste, edytowalne pola poza tabelami, zachowując wpisane wartości, w tym zero.
* Użytkownik może wybrać własną stronę startową dla każdego obszaru roboczego.
* Przed importem XLSX do tabeli formularza można poprawić przypisania kolumn i sprawdzić błędy w podglądzie. Import zachowuje istniejące wiersze.
* Projektant może włączyć kalkulator w polach liczbowych, także w tabelach, oraz przypisać akcje do ikon i odnośników w formularzu.
* W kalendarzu formularza można edytować lub usunąć wybrane wystąpienie wydarzenia, to wystąpienie wraz z kolejnymi lub całą serię.

## Poprawki i stabilizacja

* Usunięto błąd, przez który proces uruchomiony wiadomością mógł zatrzymać się na timerze pośrednim lub krawędziowym. Poprawka nie wznawia automatycznie wcześniej zatrzymanych instancji.
* Po przejęciu zadania można od razu edytować dostępne komórki tabel. Grupy pól tylko do odczytu pozostają zablokowane.
