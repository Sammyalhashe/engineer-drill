"""An intentionally small offline deck; live study generates fresh cards."""

SEEDS = [
    (
        "concurrency",
        "A C++ thread writes `data = 42` then `ready.store(true, std::memory_order_relaxed)`. Another spins on a relaxed load of `ready` and then reads non-atomic `data`. Is this safe? How would you fix it?",
        "No. Relaxed operations on `ready` do not synchronize the threads. The non-atomic access to `data` has a data race, so the program has undefined behavior. A release store paired with an acquire load that observes that store establishes happens-before and publishes the prior write. A mutex is another option. This assumes `data` is not modified again without synchronization.",
        "Distinguish atomicity of the flag from publication of the payload.",
    ),
    (
        "concurrency",
        "What is the difference between lock-free and wait-free progress? Can a lock-free algorithm starve one thread?",
        "Lock-free guarantees system-wide progress: some operation completes despite contention. Wait-free bounds each operation's completion in its own steps, independent of other threads. Lock-free algorithms can starve an individual thread. Neither property automatically gives a useful wall-clock latency bound under preemption, allocation, or page faults.",
        "Whose progress does each guarantee describe?",
    ),
    (
        "concurrency",
        "Why can two threads updating independent counters on the same cache line run much slower than when the counters are separated?",
        "Coherence operates on cache lines. Writes by different cores force ownership of the shared line to bounce even though the counters are logically independent: false sharing. Separate hot fields onto appropriate cache-line boundaries or use per-thread counters and aggregate. Measure on the target CPU; padding has memory and locality costs.",
        "Think about the unit of coherence rather than the unit of a source-language variable.",
    ),
    (
        "c++",
        "Why should a polymorphic base class often have a virtual destructor? What happens when deleting a derived object through a base pointer without one?",
        "For ordinary deletion through a base pointer, a virtual destructor dispatches destruction to the most-derived type. Without it, deleting a derived object through that base pointer is undefined behavior. A public virtual destructor supports polymorphic deletion; a protected nonvirtual destructor can instead prohibit deletion through the base interface. Value types need not pay for virtual dispatch.",
        "Separate ordinary value types from interfaces that own objects polymorphically.",
    ),
    (
        "c++",
        "When does `std::vector` growth invalidate pointers, references, and iterators? Does calling `reserve` guarantee they will stay valid forever?",
        "Reallocation invalidates all pointers, references, and iterators to elements. `reserve(n)` prevents reallocation only until size exceeds capacity, and can itself reallocate. Insertion without reallocation still invalidates iterators/references at or after the insertion point; erase also invalidates at and after the erased point. The past-the-end iterator changes on append. Use stable handles or a suitable container if addresses must remain stable.",
        "Capacity and element position are two distinct sources of invalidation.",
    ),
    (
        "c++",
        "Why is returning a `std::string_view` into a local `std::string` broken? Does returning the view extend the string's lifetime?",
        "A string_view is a non-owning pointer and length. Destruction of the local string leaves the view dangling; returning it does not extend the owner's lifetime. Return an owning string or require storage owned by a caller that outlives all uses. Small-string optimization does not make a dangling view valid.",
        "Track the lifetime of the owner, not just the view object.",
    ),
    (
        "rust",
        "What different guarantees do `Send` and `Sync` express? Why is `Rc<T>` unsuitable for sharing across threads?",
        "`Send` means ownership can safely move between threads. `Sync` means shared references can safely be sent between threads (`&T: Send`). Rc uses non-atomic reference counts, so moving or sharing Rc aliases across threads could race. Arc uses atomic counts, but its contents still need the appropriate Send/Sync bounds and synchronization for mutable access.",
        "Atomic reference counting protects ownership metadata, not arbitrary mutation of the payload.",
    ),
    (
        "rust",
        "Why can't you push onto a Rust `Vec` while keeping a reference to an element that you will use afterward? What alternatives preserve safety?",
        "Push requires a mutable borrow while the element reference holds a shared borrow; growth can also reallocate, invalidating that reference. End the reference's use before pushing, store an index and reborrow after mutation, or use a storage design with appropriate stable handles. Preallocating alone does not change the borrow rules of Vec's API.",
        "The API must be safe for all valid capacity states.",
    ),
    (
        "rust",
        "Why doesn't `Pin<Box<T>>` automatically make every operation on `T` safe for a self-referential type? What does pinning actually promise?",
        "For a !Unpin value, pinning restricts moving the pointee after pinning and requires its storage to remain valid until destruction according to the pinning contract. It does not create valid self-references, enforce initialization order, or prove unsafe projections correct. Structural pinning and Drop implementations must uphold invariants. Most types are Unpin and get no additional move restriction from Pin.",
        "Pin is a contract around movement, not a validator for internal pointers.",
    ),
    (
        "low-level",
        "What is the difference between undefined behavior and implementation-defined behavior in C or C++? Give one example of each.",
        "Undefined behavior imposes no language requirements: examples include signed integer overflow and dereferencing a dangling pointer. Implementation-defined behavior is a documented choice made by the implementation, such as whether plain char is signed. Unspecified behavior allows a choice without requiring documentation. Optimizers may assume undefined behavior never occurs in well-defined executions.",
        "Which category requires the implementation to document its choice?",
    ),
    (
        "low-level",
        "A program has good asymptotic complexity but stalls on a large pointer-linked structure. Why might a contiguous layout be faster?",
        "Pointer chasing introduces dependent memory loads that limit memory-level parallelism. Scattered allocations hurt cache/TLB locality and prefetching. Contiguous data improves spatial locality and often enables vectorization and hardware prefetch. Measure cache misses, stalls, allocation overhead, and workload shape; contiguous layouts can make insertion and stable-address requirements harder.",
        "Big-O ignores cache lines, translation, and dependent load latency.",
    ),
    (
        "low-level",
        "Why is casting an arbitrary byte buffer to a struct pointer a fragile way to decode a network packet?",
        "The address may violate alignment; language object-lifetime and aliasing rules may forbid the access; padding/layout vary; endianness may differ; and the buffer may be too short. Validate bounds and decode fields explicitly, or use carefully valid copies into suitable scalar objects followed by endian conversion. Packed structs alone do not solve all these problems.",
        "Consider both the wire format and the language's memory model.",
    ),
    (
        "firmware",
        "Why is `volatile` often used for memory-mapped device registers, and why is it insufficient for thread synchronization or every device-ordering requirement?",
        "Volatile accesses tell the compiler these observable accesses must occur according to implementation rules. It does not provide C/C++ atomicity or inter-thread happens-before. Device ordering can also depend on CPU barriers, memory attributes, bus semantics, and platform accessors. Use documented MMIO primitives for the target and atomics/locks for normal shared memory. A register read may itself have side effects.",
        "Compiler visibility, CPU ordering, and language synchronization are separate concerns.",
    ),
    (
        "firmware",
        "An interrupt handler and main loop share a ring buffer on a single-core microcontroller. Is the design automatically race-free? What must you check?",
        "No. Interrupts interleave operations with the main loop. Check ownership of indices, access width/alignment, atomicity, publication order, overflow policy, and reentrancy or nested interrupts. A single-producer/single-consumer design can simplify ownership but still needs target-appropriate synchronization. Short interrupt-masked critical sections may be appropriate; blocking mutexes in an ISR can deadlock.",
        "Single-core execution still allows preemption between instructions.",
    ),
    (
        "firmware",
        "A DMA peripheral writes a receive buffer, but the CPU reads stale data. What could explain this on a system with a non-coherent data cache?",
        "The CPU may hold cached copies while DMA updates RAM. Follow the platform's DMA API for ownership, cache maintenance, barriers, and cache-line alignment. Clean/invalidate requirements depend on transfer direction and platform. Dirty neighboring data sharing a line can be lost through careless invalidation. Volatile does not establish DMA cache coherence.",
        "Ask which agent owns each copy of the data and when ownership transfers.",
    ),
    (
        "architecture",
        "A service retries a request after a timeout. Why can a successful operation happen twice, and how would you design for it?",
        "A timeout does not prove failure: the server may commit and lose the reply. Retrying can repeat the effect. Use an idempotency key tied to the logical operation and atomically persist deduplication with its effect/result. Define key scope, expiry, concurrent duplicate behavior, and failure recovery. An in-memory cache alone is insufficient across crashes.",
        "Distinguish failure of the operation from failure to observe its result.",
    ),
    (
        "architecture",
        "What is backpressure, and why doesn't an unbounded queue solve a producer-consumer throughput mismatch?",
        "Backpressure makes downstream capacity constrain upstream production. An unbounded queue hides overload while memory usage and latency grow; it cannot fix sustained arrival rate above service rate. Use bounded queues and an explicit policy: slow producers, reject, shed, coalesce, or persist work. Monitor queue age and depth, and account for deadlines and fairness.",
        "A queue absorbs bursts; it does not create processing capacity.",
    ),
    (
        "architecture",
        "When designing a cache, what correctness questions should you answer before choosing an eviction policy?",
        "Define the source of truth, acceptable staleness, invalidation/update strategy, consistency between writes and reads, concurrent fill behavior, and failure handling. Consider stampedes, negative caching, key/version scope, and sensitive-data isolation. An eviction policy manages capacity; it does not determine whether cached answers are valid.",
        "First define when a cached result is allowed to be used.",
    ),
]


def seed_cards() -> list[dict]:
    return [
        {
            "kind": "knowledge",
            "topic": topic,
            "project": "",
            "question": q,
            "answer": answer,
            "hints": [hint],
            "references": [],
            "context": None,
            "origin": "offline",
        }
        for topic, q, answer, hint in SEEDS
    ]
