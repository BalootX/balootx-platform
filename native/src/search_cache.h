#ifndef BALOOT_NATIVE_SEARCH_CACHE_H
#define BALOOT_NATIVE_SEARCH_CACHE_H

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <unordered_map>

namespace baloot::native_search {

enum class bound_kind : uint8_t {
    exact = 0u,
    lower = 1u,
    upper = 2u,
};

template <class Key, class Value, class Hash>
class bounded_transposition_table {
public:
    struct entry {
        Value result{};
        bound_kind bound{bound_kind::exact};
    };

    explicit bounded_transposition_table(uint32_t maximum_entries)
        : maximum_entries_(maximum_entries) {
        entries_.reserve(std::min<uint32_t>(maximum_entries, 1000000u));
    }

    std::size_t size() const noexcept { return entries_.size(); }
    uint32_t capacity() const noexcept { return maximum_entries_; }

    std::optional<Value> probe(const Key& key, int32_t& alpha, int32_t& beta) const {
        const auto found = entries_.find(key);
        if (found == entries_.end()) return std::nullopt;
        const auto& saved = found->second;
        if (saved.bound == bound_kind::exact) return saved.result;
        if (saved.bound == bound_kind::lower) {
            if (saved.result.value >= beta) return saved.result;
            if (saved.result.value > alpha) alpha = saved.result.value;
        } else {
            if (saved.result.value <= alpha) return saved.result;
            if (saved.result.value < beta) beta = saved.result.value;
        }
        if (beta <= alpha) return saved.result;
        return std::nullopt;
    }

    void store(const Key& key, const Value& result, int32_t search_alpha, int32_t search_beta) {
        if (maximum_entries_ == 0u) return;
        const auto bound = result.value <= search_alpha
            ? bound_kind::upper
            : (result.value >= search_beta ? bound_kind::lower : bound_kind::exact);
        if (const auto existing = entries_.find(key); existing != entries_.end()) {
            const auto prev_bound = existing->second.bound;
            const bool upgrade = bound == bound_kind::exact
                || (prev_bound != bound_kind::exact
                    && (bound != prev_bound
                        || (bound == bound_kind::lower && result.value > existing->second.result.value)
                        || (bound == bound_kind::upper && result.value < existing->second.result.value)));
            if (upgrade) {
                existing->second = entry{result, bound};
            }
            return;
        }
        if (entries_.size() < maximum_entries_) {
            entries_.emplace(key, entry{result, bound});
        }
    }

private:
    uint32_t maximum_entries_{0u};
    std::unordered_map<Key, entry, Hash> entries_;
};

template <class Key, class Move, class Hash>
class bounded_preferred_table {
public:
    explicit bounded_preferred_table(uint32_t maximum_entries)
        : maximum_entries_(maximum_entries) {
        entries_.reserve(std::min<uint32_t>(maximum_entries, 1000000u));
    }

    std::size_t size() const noexcept { return entries_.size(); }
    uint32_t capacity() const noexcept { return maximum_entries_; }

    std::optional<Move> find(const Key& key) const {
        const auto found = entries_.find(key);
        if (found == entries_.end()) return std::nullopt;
        return found->second;
    }

    void store(const Key& key, Move move) {
        if (maximum_entries_ == 0u) return;
        if (const auto existing = entries_.find(key); existing != entries_.end()) {
            existing->second = move;
            return;
        }
        if (entries_.size() < maximum_entries_) {
            entries_.emplace(key, move);
        }
    }

private:
    uint32_t maximum_entries_{0u};
    std::unordered_map<Key, Move, Hash> entries_;
};

} // namespace baloot::native_search

#endif
