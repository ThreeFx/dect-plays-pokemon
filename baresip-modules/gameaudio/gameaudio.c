/**
 * @file gameaudio.c  The game's sound as the audio source of every call
 *
 * The DECT plays Pokémon client (dpp/phone.py) sends the emulator's sound to
 * a local UDP port, as datagrams of 16-bit mono samples (native byte order)
 * at 16 kHz. Each call has a jitter buffer of its own that every datagram is
 * copied into, so all callers hear the same thing. The game and the phone line
 * keep time by different clocks: when the game runs ahead, the buffer drops its
 * oldest samples; when it falls behind, the call hears silence until enough has
 * arrived again.
 *
 * Configuration (see write_config in dpp/phone.py):
 *
 *   module            gameaudio.so
 *   module            auresamp.so       to the codec's sampling rate
 *   audio_source      gameaudio,game    (baresip needs a device; it is not used)
 *   gameaudio_listen  127.0.0.1:5000
 *   ausrc_srate       16000
 *   ausrc_channels    1
 */
#include <re_atomic.h>
#include <re.h>
#include <rem.h>
#include <baresip.h>

enum {
	SRATE  = 16000,  /* what the client sends */
	MIN_MS = 60,     /* buffered before a call hears anything, also after running empty */
	MAX_MS = 240,    /* more than this, and the oldest samples are dropped */
};

struct ausrc_st {
	struct le le;          /* in sources */
	struct aubuf *aubuf;
	struct ausrc_prm prm;
	size_t sampc;          /* samples per packet */
	RE_ATOMIC bool run;
	thrd_t thread;
	ausrc_read_h *rh;
	void *arg;
};

static struct ausrc *ausrc;
static struct udp_sock *sock;
static struct list sources;  /* the calls' struct ausrc_st, guarded by lock */
static mtx_t *lock;


static size_t ms_to_bytes(size_t ms)
{
	return SRATE * ms / 1000 * sizeof(int16_t);
}


static void recv_handler(const struct sa *src, struct mbuf *mb, void *arg)
{
	size_t size = mbuf_get_left(mb) & ~(size_t)1;  /* whole samples only */
	struct le *le;
	(void)arg;

	if (!sa_is_loopback(src) || !size)
		return;

	mtx_lock(lock);
	for (le = sources.head; le; le = le->next) {
		struct ausrc_st *st = le->data;
		(void)aubuf_write(st->aubuf, mbuf_buf(mb), size);
	}
	mtx_unlock(lock);
}


static int play_thread(void *arg)
{
	struct ausrc_st *st = arg;
	uint64_t ts = tmr_jiffies();
	int16_t *sampv;

	sampv = mem_alloc(st->sampc * sizeof(int16_t), NULL);
	if (!sampv)
		return ENOMEM;

	while (re_atomic_rlx(&st->run)) {
		struct auframe af;

		sys_msleep(4);
		if (ts > tmr_jiffies())
			continue;

		aubuf_read_samp(st->aubuf, sampv, st->sampc);
		auframe_init(&af, AUFMT_S16LE, sampv, st->sampc,
			     st->prm.srate, st->prm.ch);
		af.timestamp = ts * 1000;
		st->rh(&af, st->arg);

		ts += st->prm.ptime;
	}

	mem_deref(sampv);
	return 0;
}


static void destructor(void *arg)
{
	struct ausrc_st *st = arg;

	if (re_atomic_rlx(&st->run)) {
		re_atomic_rlx_set(&st->run, false);
		thrd_join(st->thread, NULL);
	}

	mtx_lock(lock);
	list_unlink(&st->le);
	mtx_unlock(lock);

	mem_deref(st->aubuf);
}


static int alloc_handler(struct ausrc_st **stp, const struct ausrc *as,
			 struct ausrc_prm *prm, const char *dev,
			 ausrc_read_h *rh, ausrc_error_h *errh, void *arg)
{
	struct ausrc_st *st;
	int err;
	(void)dev;
	(void)errh;

	if (!stp || !as || !prm || !rh)
		return EINVAL;

	if (prm->fmt != AUFMT_S16LE || prm->srate != SRATE || prm->ch != 1) {
		warning("gameaudio: needs 16-bit mono at %u Hz, got %s %u Hz "
			"%u ch (set ausrc_srate and ausrc_channels)\n",
			SRATE, aufmt_name(prm->fmt), prm->srate, prm->ch);
		return ENOTSUP;
	}

	st = mem_zalloc(sizeof(*st), destructor);
	if (!st)
		return ENOMEM;

	st->prm   = *prm;
	st->sampc = prm->srate * prm->ch * prm->ptime / 1000;
	st->rh    = rh;
	st->arg   = arg;

	err = aubuf_alloc(&st->aubuf, ms_to_bytes(MIN_MS), ms_to_bytes(MAX_MS));
	if (err)
		goto out;

	mtx_lock(lock);
	list_append(&sources, &st->le, st);
	mtx_unlock(lock);

	re_atomic_rlx_set(&st->run, true);
	err = thread_create_name(&st->thread, "gameaudio", play_thread, st);
	if (err)
		re_atomic_rlx_set(&st->run, false);

 out:
	if (err)
		mem_deref(st);
	else
		*stp = st;

	return err;
}


static int module_init(void)
{
	struct sa laddr;
	int err;

	if (conf_get_sa(conf_cur(), "gameaudio_listen", &laddr)) {
		warning("gameaudio: gameaudio_listen is not set\n");
		return EINVAL;
	}

	err = mutex_alloc(&lock);
	err |= udp_listen(&sock, &laddr, recv_handler, NULL);
	err |= ausrc_register(&ausrc, baresip_ausrcl(), "gameaudio",
			      alloc_handler);
	if (err)
		return err;

	info("gameaudio: listening on %J\n", &laddr);
	return 0;
}


static int module_close(void)
{
	ausrc = mem_deref(ausrc);
	sock  = mem_deref(sock);
	lock  = mem_deref(lock);
	return 0;
}


EXPORT_SYM const struct mod_export DECL_EXPORTS(gameaudio) = {
	"gameaudio",
	"ausrc",
	module_init,
	module_close
};
