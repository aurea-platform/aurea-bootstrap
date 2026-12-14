# 2026.12.3

## Najważniejsze nowości

* Przebudowano sklep funkcjonalności (Features Store). Nowy katalog umożliwia przeglądanie funkcjonalności według kategorii, filtrowanie i wyszukiwanie oraz korzystanie z interaktywnego przewodnika CUBE. Szczegóły funkcjonalności udostępniają podgląd list i formularzy oraz prezentację stron Wiki. Projektant może skonfigurować i dodać wybraną funkcjonalność z zachowaniem kontekstu menu. Podglądy nie zapisują danych ani nie wykonują akcji.
* Kontrolka słownikowa (Dictionary) może prezentować wartości w rozwijanym drzewie i umożliwia wybór pojedynczego rekordu z zachowaniem informacji o jego miejscu w hierarchii. Projektant włącza ten widok w kreatorze formularzy, korzystając z dotychczasowej konfiguracji źródła słownika. Wyszukiwanie odbywa się w hierarchii zbudowanej z maksymalnie 5000 przefiltrowanych rekordów. **Dotychczasową osobną kontrolkę drzewa wycofano.** Przed aktualizacją należy zweryfikować korzystające z niej formularze i dostosować ich konfigurację.
* Przywrócono i rozbudowano funkcjonalność osadzania zewnętrznych aplikacji (Frame Extension). Można ją konfigurować w sklepie funkcjonalności, definiować jej parametry i korzystać z rozszerzonego widoku. Osadzana aplikacja musi być dostępna przez HTTPS i zezwalać na osadzanie w ramce.

## Zmiany dla administratorów

* Aplikacje zewnętrzne udostępniające funkcjonalności List i Form zgodne z API Aurea można teraz podłączać do platformy przez publiczne adresy HTTPS, bez konieczności umieszczania usług w tej samej sieci co Aurea. W ustawieniach aplikacji można skonfigurować uwierzytelnianie za pomocą klucza API lub OAuth2 Client Credentials, korzystając z poświadczeń organizacji, oraz sprawdzić połączenie i dostępne funkcjonalności. Dotychczasowy sposób rejestrowania aplikacji pozostaje dostępny.

## Usprawnienia i rozwój funkcji

* W Modelerze obok nazwy projektu wyświetlana jest jego wersja. Przebudowano również historię wydań Aurea na stronie Informacje, dodając wyszukiwany wybór wersji, nawigację między wydaniami i bezpośrednie odnośniki do poszczególnych notatek.

## Poprawki i stabilizacja

* Poprawiono zgodność układu formularza w kreatorze i trybie Form Demo, w szczególności podglądy telefonu i tabletu, układ kolumn oraz ustawienie wypełniania pozostałej części wiersza. Reset formularza demonstracyjnego przywraca wartości początkowe, w tym skonfigurowane wartości domyślne.
* Poprawiono przypisywanie nowo przesyłanych załączników i ich kolejnych wersji do pól formularzy oraz panelu załączników, również gdy pliki mają takie same nazwy.
