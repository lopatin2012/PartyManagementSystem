# app_cz/management/commands/check_desync_uips.py

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        'Проверяет регистрацию УИП в рассинхроне в ЧЗ методом '
        '/party-numbers/check (без резервирования).'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit',
            type=int,
            default=0,
            help='Максимум УИП за прогон (0 — все)',
        )

    def handle(self, *args, **options):
        from app_cz.services.desync_resolution import check_uip_in_cz
        from app_cz.services.party_service import get_reserved_party_numbers
        from app_uip.models import PartyStatusChoices, UIP

        limit = options['limit'] or 0
        queryset = (
            UIP.objects
            .filter(
                is_desync=True,
                status__in=[
                    PartyStatusChoices.RESERVED_CZ,
                    PartyStatusChoices.RESERVED_LOCAL,
                ],
            )
            .exclude(number='')
            .order_by('updated_at')
        )
        total = queryset.count()
        if limit:
            queryset = queryset[:limit]

        self.stdout.write(
            f'УИП в рассинхроне: {total}, к проверке: '
            f'{min(total, limit) if limit else total}'
        )

        reserved_numbers = get_reserved_party_numbers()
        if reserved_numbers is None:
            self.stderr.write(
                'Список резерва ЧЗ недоступен — проверка не выполнена.'
            )
            return

        counts = {'reserved': 0, 'registered': 0, 'deleted': 0, 'desync': 0}
        errors = []
        checked = 0

        for uip in queryset.iterator():
            checked += 1
            result = check_uip_in_cz(
                uip,
                source='service',
                reserved_numbers=reserved_numbers,
            )
            counts[result['result']] = counts.get(result['result'], 0) + 1
            if result.get('is_error'):
                errors.append(f'{uip.number}: {result.get("message")}')
            if checked % 100 == 0:
                self.stdout.write(f'Проверено: {checked}')

        self.stdout.write(self.style.SUCCESS(
            f'Проверено: {checked}; в резерве: '
            f'{counts["reserved"]}; зарегистрировано: {counts["registered"]}; '
            f'удалено сгоревших: {counts["deleted"]}; '
            f'осталось в рассинхроне: {counts["desync"]}; ошибок: '
            f'{len(errors)}'
        ))
        for error in errors[:20]:
            self.stdout.write(f'  {error}')
