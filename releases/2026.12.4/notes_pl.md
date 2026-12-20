# 2026.12.4

## Najważniejsze nowości

* Dodano obsługę decyzji DMN. W Modelerze można graficznie projektować reguły decyzyjne i wykorzystywać je w zadaniach reguł biznesowych (Business Rule Task) na diagramach BPMN. Tę samą decyzję można przypisać do przycisku na formularzu startowym lub w zadaniu, np. aby sprawdzić ścieżkę akceptacji przed zapisaniem danych. Z akcji formularza można też korzystać przez MCP. REST API pozwala wykonać decyzję ze wskazanej wersji projektu bez uruchamiania procesu.
* Nowa kontrolka Siatka danych (DataGrid) umożliwia wprowadzanie danych w wierszach formularza i importowanie ich z plików XLSX. W kreatorze formularzy można określić typy, kolejność i szerokości kolumn oraz włączyć import z Excela również w istniejących tabelach.
* W szczegółach projektu administrator może sprawdzić, które aktywne instancje procesów można przenieść do wskazanej wersji projektu. Może przenieść wybrane instancje lub wszystkie spełniające warunki dla danej pary wersji, niezależnie od filtrów listy.
* Treść strony Wiki można redagować bezpośrednio w edytorze Markdown lub wyświetlić na niej dokument z wybranej wersji projektu w trybie tylko do odczytu. Dokumentacja może zawierać ilustracje i odnośniki do innych dokumentów projektu. Pliki graficzne można dodawać i przeglądać w Modelerze.

## Zmiany dla administratorów

* W panelu zarządzania użytkownikami można sprawdzać, nadawać i odbierać uprawnienia Superadministratora. Zmiana uprawnień powoduje wylogowanie użytkownika.
* Grupy mogą mieć atrybuty nadane ręcznie lub mapowane z LDAP. Atrybuty synchronizowane z LDAP są w Aurea tylko do odczytu. Projektant może ograniczyć listę grup dostępnych w polu formularza na podstawie ich atrybutów.
* Rozszerzenia korzystające z OAuth2 Client Credentials mogą działać przez HTTP w sieci prywatnej, jeśli nazwa hosta wskazuje wyłącznie na adresy prywatne. Dla adresów publicznych nadal wymagany jest HTTPS.

## Usprawnienia i rozwój funkcji

* Skrypty Groovy mogą wysyłać komunikaty procesowe za pomocą `ctx.messages().emit()`, np. aby asynchronicznie uruchomić inny proces. Komunikat jest wysyłany dopiero po zatwierdzeniu transakcji.
* Słownik hierarchiczny może pobierać kolejne gałęzie podczas ich rozwijania.
* W nagłówku zwiniętej sekcji formularza można wyświetlić podsumowanie, np. łączną wartość pozycji zamówienia.
* Przy przypisywaniu grupy do roli w procesie można teraz wskazać grupę także po jej dokładnej nazwie.
* Na liście załączników widoczne są miniatury obrazów. Z poziomu podglądu można przechodzić między plikami w bieżącym folderze.

## Poprawki i stabilizacja

* Poprawiono archiwizację i przywracanie projektów, których kilka wersji korzysta z tego samego modelu procesu.
* Po wygaśnięciu zastępstwa zastępca zachowuje odpowiedzialność za zadania, które wcześniej przejął.
* Poprawiono walidację daty i godziny dla pól wymagających wartości z przeszłości lub przyszłości. Dla bieżącego dnia porównanie uwzględnia aktualną godzinę zamiast północy.
