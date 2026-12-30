# Objave na Instagram

Ova grana je odvojena od sajta. Nikada se ne spaja u `main`, jer push na `main` ponovo objavljuje sajt.

## Jednom, pre prve objave (vlasnik)

1. Repozitorijum, Settings, Environments, New environment: `instagram-tfs`.
2. U tom okruženju: Deployment branches and tags, Selected branches, samo `instagram`.
3. Required reviewers: po vašem izboru. Ako dodate sebe, svaka objava čeka vaš klik (preporučeno).
4. Environment secrets: `IG_ACCESS_TOKEN` (dugotrajni token iz Meta aplikacije).
5. Environment variables: `IG_USER_ID` (broj Instagram poslovnog naloga).
6. Instagram korisničko ime je u `nalozi.json` (`thefreesecurity`).
7. Tek kada okruženje postoji, provera veze: napraviti ili izmeniti `provera/tfs.txt` i poslati na granu. Samo čita ime naloga i limit.

## Objava

1. Folder `objave/<id>/` sa `01.jpg` do `10.jpg` (bar dve, JPEG, 1080x1350) i `opis.txt`.
2. `objava.json`:

       {"nalog": "tfs", "slajdovi": ["01.jpg", "02.jpg"], "odobrenje": {"poruka": "<id poruke>", "sha256": "<hash>"}}

3. Hash daje `python3 objavi.py hes <id>`. Svaka izmena slike ili opisa posle toga traži novo odobrenje.
4. Jedan push, jedna nova objava. Ishod je u `rezultat.json`.

`rezultat.json` sprečava drugo pokretanje. Stanje `nepoznato` ili `u toku` znači: prvo proverite na Instagramu da li je
objava izašla. Tek ako nije, obrišite `rezultat.json` i pošaljite, što je nova odluka o objavljivanju.

## Ograničenja

Repozitorijum je javan: slike i opis vide se na GitHubu pre nego što izađu na Instagram. Polje `odobrenje` nije dokaz
identiteta, jer ga može upisati svako ko može da pošalje izmenu na ovu granu; protiv toga pomaže korak 3.
