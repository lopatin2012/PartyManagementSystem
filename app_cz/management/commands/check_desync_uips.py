# app_cz/management/commands/check_desync_uips.py

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        'Проверяет УИП в рассинхроне в ЧЗ: пытается восстановить резерв '
        'или подтвердить регистрацию по коду/списку резерва.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--limit',
            type=int,
            default=0,
            help='Максимум УИП за прогон (0 — все)',
        )

    def handle(self, *args, **options):
        from django.db.models import Q
        from django.utils import timezone

        from app_cz.enums import SHORT_SHELF_LIFE_RESERVE_FROM
        from app_cz.services.desync_resolution import check_uip_in_cz
        from app_cz.services.party_service import (
            get_reserved_party_numbers,
            uip_draft_shelf_life_days,
        )
        from app_uip.models import PartyStatusChoices, UIP

        limit = options['limit'] or 0
        draft_days = uip_draft_shelf_life_days()
        queryset = (
            UIP.objects
            .filter(
                is_desync=True,
                status__in=[
                    PartyStatusChoices.RESERVED_CZ,
                    PartyStatusChoices.RESERVED_LOCAL,
                ],
                production_date__gte=timezone.now().date(),
            )
            .filter(
                Q(product_sku__product__shelf_life_in_days__gt=draft_days)
                | Q(production_date__gte=SHORT_SHELF_LIFE_RESERVE_FROM)
            )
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

        counts = {'reserved': 0, 'registered': 0, 'desync': 0}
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
            f'Проверено: {checked}; восстановлено в резерв: '
            f'{counts["reserved"]}; зарегистрировано: {counts["registered"]}; '
            f'осталось в рассинхроне: {counts["desync"]}; ошибок: '
            f'{len(errors)}'
        ))
        for error in errors[:20]:
            self.stdout.write(f'  {error}')
