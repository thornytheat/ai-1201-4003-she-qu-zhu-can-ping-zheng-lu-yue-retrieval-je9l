from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from argparse import ArgumentParser
import json
import os
import sys

from .domain import VoucherClerk, InputError
from .engine import LunchDesk, fixture_at, sample_actor


SAMPLE = 'sample_data/counter_offers.json'


def human_demo(sample):
    with TemporaryDirectory(prefix='mealrelay-') as directory:
        subject = sample_actor(sample)
        brief = sample['request']
        when = sample['clock']
        station = LunchDesk(Path(directory,'demo.sqlite'),lambda:when)
        start = station.seed(sample)
        normal = station.decide(brief,subject)
        report = station.diagnostics(brief,subject)
        issued = station.publish(sample['incident'])
        alert = station.decide(brief,subject)
        reverted = station.rollback(dict(expected_cursor=issued['cursor'],effective=when,generation=start['generation']))
        resumed = station.decide(brief,subject)
        return dict(normal=normal,diagnostics=report,update=issued,degraded=alert,restored=reverted,resumed=resumed)


def reserve_demo(sample):
    """End-to-end exercise of the reservation board against every stated rule."""
    from concurrent.futures import ThreadPoolExecutor
    with TemporaryDirectory(prefix='mealrelay-rb-') as directory:
        when = sample['clock']
        station = LunchDesk(Path(directory,'board.sqlite'),lambda:when)
        station.seed(sample)
        actor = sample_actor(sample)
        trace = {}
        # Build the board from the current frame, then shrink one stall to a tight stock.
        trace['seeded'] = station.seed_board()
        target = station.board_search()['stalls'][0]['stall_id']
        station.board_cut({'stall_id': target, 'new_stock': 1, 'reason': 'demo-reset'})
        # FR1: search only returns stalls still bookable.
        trace['search_before'] = station.board_search()
        # FR3: two bookings race for the single remaining portion; exactly one wins.
        def book(order_key):
            try:
                return station.board_book({'stall_id': target, 'order_key': order_key, 'portions': 1}, actor)
            except Exception as exc:  # the loser observes a sold-out conflict
                return {'error': type(exc).__name__, 'detail': str(exc), 'order_key': order_key}
        with ThreadPoolExecutor(max_workers=2) as running:
            raced = list(running.map(book, ['race-a', 'race-b']))
        trace['race'] = raced
        # FR4: replay the winner to prove no second portion is occupied.
        winner = next(item for item in raced if 'receipt_id' in item)
        trace['winner_replay'] = station.board_book(
            {'stall_id': target, 'order_key': winner['order_key'], 'portions': 1}, actor)
        # FR2: the receipt is redeemable; walk its lifecycle.
        trace['transit'] = station.board_transit({'receipt_id': winner['receipt_id']})
        trace['redemption'] = station.board_redeem({'receipt_id': winner['receipt_id']})
        # FR5/7/8: open stock on a fresh stall, mix small and large orders, then cut.
        mixed = target
        # The winner's redemption consumed the reset portion; reopen enough room for
        # four single-portion households and one three-portion household (7 total).
        trace['mixed_seed'] = station.board_cut({'stall_id': mixed, 'new_stock': 8, 'reason': 'open-mixed'})
        small = [station.board_book({'stall_id': mixed, 'order_key': f'small-{i}', 'portions': 1}, actor)
                 for i in range(4)]
        big = station.board_book({'stall_id': mixed, 'order_key': 'big-1', 'portions': 3}, actor)
        station.board_transit({'receipt_id': big['receipt_id']})
        cut = station.board_cut({'stall_id': mixed, 'new_stock': 3, 'reason': 'late-withdrawal'})
        trace['policy_cut'] = cut
        # FR6: displaced receipts expose their rebooking state.
        trace['displaced_lookups'] = [station.board_lookup(rid) for rid in cut['displaced_receipts']]
        trace['search_after'] = station.board_search()
        return trace



class Console:
    def __init__(self):
        self.parser = ArgumentParser(prog='mealrelay',description='社区助餐凭证履约检索')
        self.parser.add_argument('--db',default=os.getenv('DECISION_DB') or 'state/decisions.sqlite')
        self.parser.add_argument('--actor',default='operator')
        self.parser.add_argument('--role',action='append',default=[])
        self.commands = self.parser.add_subparsers(required=True)
        self.commands.add_parser('demo').set_defaults(action=self.demo)
        self.commands.choices['demo'].add_argument('--sample',default=SAMPLE)
        reserve = self.commands.add_parser('reserve-demo')
        reserve.add_argument('--sample',default=SAMPLE)
        reserve.set_defaults(action=self.reserve_demo)
        seed = self.commands.add_parser('seed')
        seed.add_argument('--sample',default=SAMPLE)
        seed.set_defaults(action=self.seed)
        self.commands.add_parser('versions').set_defaults(action=self.timeline)
        for command,target,audience in [('lunch','decide',True),('batch','batch',True),
                                        ('inspect','diagnostics',True),('publish','publish',False),('rollback','rollback',False)]:
            subcommand = self.commands.add_parser(command)
            subcommand.add_argument('input',help='path to JSON or - for stdin')
            subcommand.set_defaults(action=self.execute,target=target,use_actor=audience)

    @staticmethod
    def demo(argv):
        return human_demo(fixture_at(argv.sample))

    @staticmethod
    def reserve_demo(argv):
        return reserve_demo(fixture_at(argv.sample))

    @staticmethod
    def seed(argv):
        return LunchDesk(argv.db).seed(fixture_at(argv.sample))

    @staticmethod
    def timeline(argv):
        return LunchDesk(argv.db).store.timeline()

    @staticmethod
    def execute(argv):
        source = nullcontext(sys.stdin) if argv.input == '-' else Path(argv.input).open(encoding='utf-8')
        with source as stream:
            envelope = json.load(stream)
        command = getattr(LunchDesk(argv.db),argv.target)
        if argv.use_actor:
            active = VoucherClerk(argv.actor,frozenset(argv.role),operator=True)
            return command(envelope,active)
        return command(envelope)

    def run(self):
        request = self.parser.parse_args()
        try:
            output = request.action(request)
        except (ValueError,OSError) as error:
            json.dump({'error':str(error)},sys.stderr,ensure_ascii=False)
            print(file=sys.stderr)
            return 2
        json.dump(output,sys.stdout,indent=2,ensure_ascii=False,allow_nan=False)
        print()
        return 0


if __name__ == '__main__':
    raise SystemExit(Console().run())
